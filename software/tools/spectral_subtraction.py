from pathlib import Path
from time import perf_counter
import numpy as np
import soundfile as sf
from scipy.fft import rfft, irfft
from scipy.signal import welch, spectrogram


# ==================== SETTINGS ====================
BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parents[1]  # software/tools -> LiveScribe/
INPUT_WAV = BASE_DIR / "test_long.wav"
OUTPUT_WAV = REPO_ROOT / "outputs" / "wav" / "output_subtract.wav"
OUTPUT_PLOT = REPO_ROOT / "outputs" / "plots" / "output_subtract.png"
STRENGTH = 1.0          # Try 0.5, 1.0, 1.5
NOISE_START = 30.4      # Seconds; verify this region is speech-free
NOISE_DURATION = 3.5   # Seconds
SHOW_PLOT = True
# ==================================================


def spectral_subtraction(x, sr, noise, strength=1.0):
    # 32 ms frames, 50% overlap; fixed noise profile.
    n = 2 * max(2, round(sr * 0.016))
    hop = n // 2
    window = np.sqrt(np.hanning(n + 1)[:-1]).astype(np.float32)
    if len(noise) < n:
        raise ValueError('Noise reference must contain at least 32 ms')
    noise_power = np.mean([abs(rfft(noise[i:i+n] * window))**2
                           for i in range(0, len(noise)-n+1, hop)], axis=0)
    padded = np.pad(x, (hop, n + (-len(x) % hop)))
    out = np.zeros_like(padded)
    previous = np.ones_like(noise_power)
    for i in range(0, len(padded)-n+1, hop):
        spectrum = rfft(padded[i:i+n] * window)
        power = abs(spectrum)**2
        ratio = np.maximum(1 - strength * noise_power / (power + 1e-12), 0)
        # Power spectral subtraction, preserving the original phase.
        gain = np.sqrt(ratio)
        gain = np.maximum(gain, 0.15)
        gain = 0.6 * previous + 0.4 * gain
        previous = gain
        out[i:i+n] += irfft(spectrum * gain, n=n) * window
    return out[hop:hop+len(x)]


def main():
    if INPUT_WAV.resolve() == OUTPUT_WAV.resolve():
        raise ValueError("Input and output must be different files")
    x, sr = sf.read(INPUT_WAV, dtype='float32')
    if x.ndim != 1: raise ValueError('Expected mono audio')
    start = round(NOISE_START * sr); end = start + round(NOISE_DURATION * sr)
    if not 0 <= start < end <= len(x): raise ValueError('Invalid noise interval')
    if STRENGTH < 0: raise ValueError('Strength must be nonnegative')
    t = perf_counter()
    y = spectral_subtraction(x, sr, x[start:end], STRENGTH)
    elapsed = perf_counter()-t
    OUTPUT_WAV.parent.mkdir(parents=True, exist_ok=True)
    sf.write(OUTPUT_WAV, np.clip(y, -1, 1), sr, subtype='PCM_16')
    print(f'Saved: {OUTPUT_WAV}')
    print(f'Audio: {len(x)/sr:.3f}s; DSP: {elapsed:.3f}s; RTF: {elapsed/(len(x)/sr):.4f}')
    rms = lambda z: np.sqrt(np.mean(z*z))
    print(f'Reference-region attenuation: {20*np.log10((rms(x[start:end])+1e-12)/(rms(y[start:end])+1e-12)):.2f} dB')
    if SHOW_PLOT:
        import matplotlib.pyplot as plt
        fig, axes = plt.subplots(3, 2, figsize=(14, 10), constrained_layout=True)
        ax = axes.ravel()
        time = np.arange(len(x))/sr
        peak = max(np.max(abs(x)), np.max(abs(y)), 1e-6)
        for axis, z, title in zip(ax[:2], [x,y], ['Original', 'Denoised: spectral subtraction']):
            axis.plot(time,z,linewidth=.5); axis.set_ylim(-peak,peak)
            axis.axvspan(start/sr,end/sr,alpha=.15); axis.set_title(title); axis.set_ylabel('Amplitude'); axis.set_xlabel('Seconds')
        for z, label in [(x,'Original'),(y,'Denoised')]:
            f, psd = welch(z[start:end],sr,nperseg=min(512,end-start))
            ax[2].plot(f,10*np.log10(psd+1e-15),label=label)
        ax[2].set(title='Noise reference spectrum',xlabel='Hz',ylabel='dB/Hz'); ax[2].legend()
        for z, label in [(x,'Original'),(y,'Denoised')]:
            f, psd = welch(z, sr, nperseg=min(1024,len(z)))
            ax[3].plot(f, 10*np.log10(psd+1e-15), label=label)
        ax[3].set(title='Full recording spectrum', xlabel='Hz', ylabel='dB/Hz')
        ax[3].legend()
        segment = min(512, len(x))
        specs = [spectrogram(z, sr, window='hann', nperseg=segment, noverlap=segment*3//4) for z in (x,y)]
        dbs = [10*np.log10(p+1e-15) for f,t,p in specs]
        vmax = max(d.max() for d in dbs)
        for axis, (f,t,p), db, label in zip(ax[4:], specs, dbs, ['Original','Denoised']):
            mesh = axis.pcolormesh(t,f,db, shading='auto', vmin=vmax-80, vmax=vmax)
            axis.set(title=label+' spectrogram', xlabel='Seconds', ylabel='Hz')
        fig.colorbar(mesh, ax=list(ax[4:]), label='dB/Hz')
        OUTPUT_PLOT.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(OUTPUT_PLOT, dpi=140); print(f'Saved: {OUTPUT_PLOT}'); plt.show()

if __name__ == '__main__': main()
