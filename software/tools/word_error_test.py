from pathlib import Path
import re
import time
import numpy as np
import soundfile as sf
from jiwer import process_words

# Change these settings, then click Run in VS Code.
BASE = Path(__file__).resolve().parent
REFERENCE = (
    'The quick brown fox jumps over the lazy dog. '
    'Today we are testing a speech recognition system. '
    'The microphone captures my voice while background noise is present. '
    'Our goal is to recognize every word clearly and accurately.'
)
MODE = 'microphone'  # microphone, wav, or text
INPUT_WAV = BASE / 'output_subtract.wav'
RECORDING = BASE / 'recorded.wav'
RECORD_SECONDS = 25
SAMPLE_RATE = 16000
DEVICE = None  # default input device; set index for PCB audio input
MODEL = 'base'
HYPOTHESIS = ''  # paste existing STT output when MODE = 'text'


def normalize(text):
    text = text.casefold().replace('’', "'")
    return ' '.join(re.findall(r"[^\W_]+(?:'[^\W_]+)*", text))


def evaluate(reference, hypothesis):
    ref, hyp = normalize(reference), normalize(hypothesis)
    if not ref:
        raise ValueError('Reference must contain words.')
    result = process_words(ref, hyp)
    print('\nREFERENCE:', reference)
    print('RECOGNIZED:', hypothesis or '(no speech recognized)')
    print('\nWord alignment:')
    for chunk in result.alignments[0]:
        if chunk.type != 'equal':
            a = ' '.join(result.references[0][chunk.ref_start_idx:chunk.ref_end_idx])
            b = ' '.join(result.hypotheses[0][chunk.hyp_start_idx:chunk.hyp_end_idx])
            print(f'{chunk.type:12} {a or "—"} -> {b or "—"}')
    n = len(ref.split())
    print(f'\nReference words: {n}')
    print(f'Substitutions: {result.substitutions}')
    print(f'Deletions:     {result.deletions}')
    print(f'Insertions:    {result.insertions}')
    print(f'WER:           {100 * result.wer:.2f}%')
    return result.wer


def record():
    import sounddevice as sd
    input('\nPress Enter when ready to record...')
    print(f'Recording for {RECORD_SECONDS} seconds. Read the passage now.', flush=True)
    audio = sd.rec(int(RECORD_SECONDS * SAMPLE_RATE), samplerate=SAMPLE_RATE,
                   channels=1, dtype='float32', device=DEVICE)
    sd.wait()
    sf.write(RECORDING, np.asarray(audio), SAMPLE_RATE)
    print('Recording saved:', RECORDING)
    return RECORDING


def transcribe(path):
    from faster_whisper import WhisperModel
    model = WhisperModel(MODEL, device='cpu', compute_type='int8')
    start = time.perf_counter()
    segments, _ = model.transcribe(str(path), language='en', beam_size=1,
                                   temperature=0, vad_filter=False)
    text = ' '.join(segment.text.strip() for segment in segments)
    print(f'Transcription time: {time.perf_counter()-start:.2f} seconds')
    return text


if __name__ == '__main__':
    print('READ THIS PASSAGE:\n' + REFERENCE)
    if MODE == 'microphone':
        hypothesis = transcribe(record())
    elif MODE == 'wav':
        hypothesis = transcribe(INPUT_WAV)
    elif MODE == 'text':
        hypothesis = HYPOTHESIS
    else:
        raise ValueError('MODE must be microphone, wav, or text')
    evaluate(REFERENCE, hypothesis)
