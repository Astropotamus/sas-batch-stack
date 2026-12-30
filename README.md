# Batch Stack for Seti Astro Suite Pro

Stack many targets, one after another, in [Seti Astro Suite Pro](https://github.com/setiastro/setiastrosuitepro) (SASpro). Point it at your folder of light frames, select the targets you want, and let it run.

It is meant as a fast test: stack everything, see what deserves more attention, then give those targets the full Stacking Suite. It uses SASpro's own Quick Stack engine, so it has no distortion correction, local normalization or drizzle.

## What it does

- Finds your targets (one folder each) and lists them with frame counts, hours and the date of the last image.
- Makes one stack for each filter, exposure and frame size, saved as a 32-bit FITS file.
- Lines up on a well-matched frame, not just the first one, and lines up a target's filters on each other where it can.
- Removes hot pixels, and evens out sky glow and patterns fixed to the camera, before stacking. Hot pixels can only be found if the frames drift a little.
- Can use master or single darks and flats instead. The hot pixel and sky steps are then skipped, as they are if you turn off **Even out the sky background**.
- Uses your graphics card if SASpro can, otherwise the processor.
- Skips stacks that are already done, so you can stop and carry on later.
- Keeps a list of finished stacks in `stacks.csv` and a log in `batch_stack.log`.

It reads your light frames and never changes, moves or deletes them.

## What you need

- SASpro 2.3.4 or later. Tested with 2.3.4 and 2.3.7.
- One folder per target inside your lights folder:

```
Lights/
  M 31/
  M 51/
  NGC 281/
```

Folders inside a target's folder are searched too. The folder name is used as the target's name.

- Free disk space for temporary copies, about as much as all the frames of your largest target, plus 5 GB. They are deleted afterwards. You can put them on another drive.

## Install

1. Download `batch_stack.py`.
2. In SASpro, choose **Scripts > Add Script...** and pick the file.
3. **Batch Stack** is now in the Scripts menu. If it isn't, choose **Reload Scripts**.

## Use

1. Choose your lights folder and a folder to save the stacks in. The save folder can't be inside the lights folder.
2. Click **Scan for targets**.
3. Select the targets you want and click **Stack selected targets**.

Your settings are remembered. To stack something again, delete or rename its old stack first.

## If something goes wrong

Open an issue here, or write to potamus@astropotamus.com. Please include your SASpro version and `batch_stack.log` from your save folder. The log can contain folder names from your computer, so look it over first.

## License and author

By [Astropotamus](https://www.astropotamus.com). Copyright (C) 2026 Astropotamus. Licensed under the GNU General Public License, version 3 or later. See [LICENSE](LICENSE).

This is a community script. It is not part of SASpro.
