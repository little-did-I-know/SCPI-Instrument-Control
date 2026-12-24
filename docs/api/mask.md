# Mask Testing

Pass/fail testing against a golden trace. A mask is an upper and a lower
voltage limit over time, built from one known-good capture.

## From the command line

```bash
# 1. With a good signal connected, build the mask
scpi mask create 192.168.1.207 --voltage-tolerance 0.1 --time-tolerance 2e-6 -o mask.npz

# 2. Test 100 fresh acquisitions, keeping the ones that fail
scpi mask test 192.168.1.207 --mask mask.npz --count 100 --save-failures bad/
```

`mask test` exits with status 0 if every capture passed, **3 if any failed**,
1 if the run itself broke and 2 for bad arguments, so a script can tell a bad
signal from a broken test:

```bash
scpi mask test 192.168.1.207 --mask mask.npz
case $? in
  0) echo "good unit" ;;
  3) echo "bad unit" ;;
  *) echo "test did not run" ;;
esac
```

Saved waveform files work in place of an instrument:

```bash
scpi mask create --input golden.npz --voltage-tolerance 0.1 -o mask.npz
scpi mask test --mask mask.npz --input run1.npz run2.csv
```

## From Python

```python
from scpi_control import Oscilloscope
from scpi_control.mask import WaveformMask

scope = Oscilloscope("192.168.1.207")
scope.connect()

mask = WaveformMask.from_waveform(scope.get_waveform(1), voltage_tolerance=0.1, time_tolerance=2e-6)
result = mask.test(scope.get_waveform(1))
print(result.passed, result.worst_excursion, result.intervals)
```

`get_waveform` reads whatever the scope is holding. To judge a new acquisition
each time, use `DataCollector.capture_single`, which arms and waits first; the
command line does this for you.

## Choosing tolerances

- **Voltage tolerance** must be larger than the noise on a good signal.
- **Time tolerance** defaults to 0. With fast edges, even one sample of trigger
  jitter then fails the test, so allow a few sample intervals.
- Times are compared as captured, with no alignment step. Keep the trigger and
  timebase the same between the golden capture and the tests.

## When there is no verdict

Some captures cannot be judged. `mask test` then reports an error (status 1, or
3 if an earlier capture had already failed) and never a pass:

- it does not cover the whole mask, or is sampled more coarsely than it, which
  usually means the timebase, memory depth or enabled channels changed;
- it is clipped at the edge of the screen and would otherwise pass (clipping
  anywhere in the capture counts, including outside the mask's time span,
  because the position of clipped samples is not recorded);
- it comes from a different channel than the mask was built from;
- the scope never triggers, for example because the signal is absent.

## Limits

- Tested against the mock scope only, not on hardware.
- Clipping is detected on live acquisitions. Saved waveform files do not record
  it, so a clipped file given to `--input` is judged as it is.
- On legacy-dialect Siglent scopes the time axis does not include the trigger
  delay, so keep the delay unchanged between creating and testing.
- In NORMAL or AUTO trigger mode the command line switches to single-shot for
  the run and restores the mode afterwards. From Python, do the same.

## API

::: scpi_control.mask
    options:
      show_root_heading: false
      show_source: false
      heading_level: 3
      members_order: source
      merge_init_into_class: true
      filters:
        - "!^_"
