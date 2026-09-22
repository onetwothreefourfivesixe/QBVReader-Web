import io
import os
import re
import json
import logging
import wave
from dotenv import load_dotenv
from google.api_core.exceptions import Unauthenticated
from google.cloud import speech, texttospeech

import numpy
import aeneas.wavfile
from aeneas.executetask import ExecuteTask
from aeneas.task import Task
from aeneas.language import Language
from aeneas.syncmap import SyncMapFormat
from aeneas.task import TaskConfiguration
from aeneas.textfile import TextFileFormat
import aeneas.globalconstants as gc

from util.fetchQuestions import fetchTossup

logger = logging.getLogger(__name__)


class _NumpyCompat:
    """Restores numpy.fromstring's binary mode for aeneas's vendored wav reader.

    aeneas has been unmaintained since 2017 and aeneas/wavfile.py still calls
    numpy.fromstring(bytes, dtype=...), which numpy removed in 2.0. Without
    this, reading the generated MP3 raises and no sync map is produced, so the
    tossup text never appears while the tossup is read.

    The Dockerfile pins numpy<2 and asserts it at build time, so this is a
    no-op in production; it only rescues local environments that ended up on
    numpy 2.x. Note that such an environment also loses aeneas's cdtw/cmfcc C
    extensions and falls back to the much slower pure-Python alignment.
    """

    def __getattr__(self, name):
        return getattr(numpy, name)

    def fromstring(self, string, dtype=float, count=-1, sep=''):
        if sep == '':
            return numpy.frombuffer(string, dtype=dtype, count=count)
        return numpy.fromstring(string, dtype=dtype, count=count, sep=sep)


# Applied unconditionally: frombuffer is equivalent to the binary mode of
# fromstring on every numpy version aeneas runs against.
aeneas.wavfile.numpy = _NumpyCompat()

# Load environment variables from .env file
load_dotenv()

def saveTossupSpeaking(text="", speaking_speed=1.0, textPath='temp/myFile.txt', audioPath='temp/audio.mp3', powerMarkPath='temp/powerMarks.txt', client=None):
    '''
    Generates speech from the given text and saves it as an MP3 file. Also writes the text content to a UTF-8 encoded file excluding sentences with quotes.

    Args:
        text (str): The text to convert to speech.
        speaking_speed (float): The speed of speech generation.
        textPath (str): Path to save the text file.
        audioPath (str): Path to save the audio file.
        powerMarkPath (str): Path to save the power mark positions.
        client (TextToSpeechClient, optional): Google Cloud Text-to-Speech client. If None, a new client will be created.

    Returns:
        str: The filename of the generated audio file.
    '''
    # Remove pronunciation guides
    powerMarkPositions = [m.start() for m in re.finditer(r'\(\*\)', text)]
    print(powerMarkPositions)

    # Remove (*) from text
    sentence = re.sub(r'\([^)]*\)|\[[^]]*\]|\{[^}]*\}|\<[^>]*\>', '', text).strip()

    # Write cleaned text to file
    with open(textPath, "w", encoding='utf-8') as output_file:
        output_file.writelines(sentence + '\n' for sentence in sentence.split())

    # Write power mark positions to a separate file
    with open(powerMarkPath, "w", encoding='utf-8') as power_file:
        power_file.write(json.dumps(powerMarkPositions))

    # Create client if not provided
    if client is None:
        # Set the environment variable for Google credentials
        credentials_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        if not credentials_path:
            raise Exception("Google Application Credentials not set in .env file.")
        client = texttospeech.TextToSpeechClient()

    # Generate speech with adjusted speed
    synthesis_input = texttospeech.SynthesisInput(text=sentence)
    voice = texttospeech.VoiceSelectionParams(
        language_code="en-US",
        ssml_gender=texttospeech.SsmlVoiceGender.MALE,
        name="en-US-Polyglot-1"
    )
    audio_config = texttospeech.AudioConfig(
        audio_encoding=texttospeech.AudioEncoding.MP3,
        speaking_rate=speaking_speed
    )

    try:
        response = client.synthesize_speech(
            input=synthesis_input, voice=voice, audio_config=audio_config
        )
    except Unauthenticated:
        # The service-account token is signed and expiry-checked against the
        # local clock. WSL's clock stalls while the host sleeps, so a cached
        # token can be dead while still looking valid. A fresh client signs a
        # new one, which recovers unless the clock is more than an hour off.
        logger.warning("TTS access token rejected; retrying with a fresh client")
        try:
            response = texttospeech.TextToSpeechClient().synthesize_speech(
                input=synthesis_input, voice=voice, audio_config=audio_config
            )
        except Unauthenticated as e:
            raise RuntimeError(
                "Google rejected the TTS credentials twice. If the key in "
                "GOOGLE_APPLICATION_CREDENTIALS is still enabled, the system "
                "clock is probably wrong (on WSL: `sudo hwclock -s`)."
            ) from e

    # Write the audio content to a file
    with open(audioPath, "wb") as audio_file:
        audio_file.write(response.audio_content)
    #print(f'Audio content written to file "{audioPath}"')

    return powerMarkPositions


def generateTossupTextSync(audio_file_path="temp/audio.mp3", text_file_path="temp/myFile.txt", sync_map_file_path="temp/syncmap.json"):
    """Align the spoken audio to the text, word by word.

    Returns True if a sync map was written. Without one the reader cannot show
    the tossup text as it is read, so failures are logged rather than swallowed.
    """
    try:
        # Configure task
        config = TaskConfiguration()
        config[gc.PPN_TASK_LANGUAGE] = Language.ENG
        config[gc.PPN_TASK_IS_TEXT_FILE_FORMAT] = TextFileFormat.PLAIN
        config[gc.PPN_TASK_OS_FILE_FORMAT] = SyncMapFormat.JSON
        task = Task()
        task.configuration = config

        # Set file paths
        task.audio_file_path_absolute = audio_file_path
        task.text_file_path_absolute = text_file_path
        task.sync_map_file_path_absolute = sync_map_file_path

        # Process task
        ExecuteTask(task).execute()

        # Print produced sync map
        task.output_sync_map_file()

        return os.path.exists(sync_map_file_path)

    except Exception as e:
        logger.error(
            "Text/audio alignment failed for %s — the tossup text will not be "
            "shown while it is read. %s: %s",
            audio_file_path, type(e).__name__, e, exc_info=True
        )
        return False

# ----------------------------------------------------------------------
# Speech to text, for answers spoken into the microphone
# ----------------------------------------------------------------------

class TranscriptionError(Exception):
    """Google could not be asked, or refused to answer. Distinct from an
    empty transcript, which means the recording held no speech."""


def _wav_params(data: bytes):
    """(sample_rate, channels) from a RIFF/WAV header, or None if the bytes
    are not a WAV file. The browser records LINEAR16 into a WAV container so
    the server does not have to guess the device's sample rate."""
    try:
        with wave.open(io.BytesIO(data), 'rb') as wf:
            if wf.getsampwidth() != 2:
                return None
            return wf.getframerate(), wf.getnchannels()
    except (wave.Error, EOFError):
        return None


def audioToText(audioPath='temp/audio.mp3', audio_bytes=None, client=None):
    """Transcribe a short spoken answer.

    Reads `audio_bytes` if given, otherwise the file at `audioPath`. The audio
    must be LINEAR16; when it carries a WAV header the sample rate and channel
    count are taken from it, otherwise 48 kHz stereo is assumed.

    Returns the transcript, or '' when the recording contained no recognisable
    speech. Raises TranscriptionError if the request itself failed, so the
    caller can tell a silent player from a broken service.
    """
    if audio_bytes is None:
        with open(audioPath, 'rb') as wf:
            audio_bytes = wf.read()

    sample_rate, channels = _wav_params(audio_bytes) or (48000, 2)
    audio = speech.RecognitionAudio(content=audio_bytes)
    config = speech.RecognitionConfig(
        encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
        sample_rate_hertz=sample_rate,
        language_code="en-US",
        audio_channel_count=channels,
        enable_automatic_punctuation=True,
        use_enhanced=True,
        model="latest_short",
    )

    if client is None:
        client = speech.SpeechClient()

    # Buzz answers are short clips, so use the synchronous recognize() instead
    # of long_running_recognize(): the latter queues/polls an operation (meant
    # for audio > 1 min) and is several seconds slower for a few-second answer.
    try:
        try:
            response = client.recognize(config=config, audio=audio)
        except Unauthenticated:
            # Same stale-token problem as synthesis above: retry once with a
            # client that signs a fresh token.
            logger.warning("STT access token rejected; retrying with a fresh client")
            response = speech.SpeechClient().recognize(config=config, audio=audio)
    except Exception as e:
        logger.error(f"Error in audioToText: {e}")
        raise TranscriptionError(str(e)) from e

    answer = " ".join(
        result.alternatives[0].transcript for result in response.results if result.alternatives
    )
    return answer.strip()
