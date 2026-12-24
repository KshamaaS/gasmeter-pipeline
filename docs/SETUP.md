# Setup

Everything runs on an ordinary laptop. It was developed and tested on a MacBook (Apple silicon, macOS, Python
3.13 from Anaconda). Linux works the same way; Windows has not been tested.

## 1. Python

Python 3.9 or newer. Check with:

```
python3 --version
```

Anaconda, Miniconda, Homebrew Python or the python.org installer all work. A separate environment is
recommended so the packages do not clash with other projects:

```
conda create -n gasmeter python=3.12
conda activate gasmeter
```

or, without conda:

```
python3 -m venv ~/venvs/gasmeter
source ~/venvs/gasmeter/bin/activate
```

## 2. ffmpeg

The pipeline uses `ffmpeg` and `ffprobe` to decode the video.

* macOS: install Homebrew (https://brew.sh), then `brew install ffmpeg`
* Ubuntu / Debian: `sudo apt install ffmpeg`
* conda (any system): `conda install -c conda-forge ffmpeg`

Check with `ffmpeg -version`. The pipeline stops with a clear message if it cannot find ffmpeg.

## 3. The code and its packages

```
git clone <repository URL> gasmeter_pipeline
cd gasmeter_pipeline
pip3 install -r requirements.txt
```

`requirements.txt` installs OpenCV, NumPy and Matplotlib. Nothing else is needed: no GPU, no internet connection
while running, no external services.

## 4. Check the installation

```
python3 run_pipeline.py --help
python3 -c "import cv2, numpy, matplotlib; print('ok')"
```

## Disk space and computer

* The footage itself is only read, never copied or changed. It can stay on an external drive or inside
  `.tar` / `.zip` archives.
* Results need space of their own, mostly per clip caches that make reruns fast. As a guide: one week of one
  camera pair (about 7,900 one minute clips) needs about 5 GB; April and May together needed about 15 GB.
  If the computer is nearly full, write the results to an external drive (`--out /Volumes/<drive>/...`).
* Keep footage and results outside iCloud, Dropbox or OneDrive folders: syncing thousands of small files slows
  everything down and can break resuming.
* More CPU cores make it faster (`--workers`, see [RUNNING.md](RUNNING.md)). 16 GB of memory is plenty; Stage 4
  on a week of footage peaks at about 3 GB.
