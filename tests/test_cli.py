"""`scpi` unified command-line tool: subcommands, error handling, lazy imports."""

import subprocess
import sys

import numpy as np
import pytest

from scpi_control import cli
from scpi_control.waveform_io import load_waveform

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _stray_files(directory):
    # conftest drops a fake-home dir into tmp_path; anything else is the CLI's doing
    return [p for p in directory.iterdir() if p.name != "fake-home"]


def run(argv, capsys):
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# ---- idn -------------------------------------------------------------------


def test_idn_mock_prints_identity(capsys):
    code, out, err = run(["idn", "--mock"], capsys)
    assert code == 0
    assert "Siglent" in out
    assert err == ""


def test_idn_unreachable_host_is_clean_error(capsys):
    code, out, err = run(["idn", "192.0.2.1", "--timeout", "0.3"], capsys)
    assert code == 1
    assert out == ""
    assert err.startswith("error:")
    assert "Traceback" not in err


def test_idn_requires_host_or_mock(capsys):
    code, out, err = run(["idn"], capsys)
    assert code == 2
    assert "host" in err.lower()


@pytest.mark.parametrize("bad", ["-evil", "a b", "host\nname", ""])
def test_bad_host_rejected_before_connecting(bad, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_open_scope", lambda *a, **k: pytest.fail("must not connect"))
    code, out, err = run(["idn", "--", bad], capsys)
    assert code == 2
    assert "invalid host" in err


# ---- capture ---------------------------------------------------------------


def test_capture_npz_roundtrip(tmp_path, capsys):
    out_file = tmp_path / "cap.npz"
    code, out, err = run(["capture", "--mock", "--channels", "1", "-o", str(out_file)], capsys)
    assert code == 0, err
    loaded = load_waveform(out_file)
    assert len(loaded.voltage) > 100
    assert float(np.ptp(loaded.voltage)) > 0.1  # real signal, not flat
    assert "cap.npz" in out


def test_capture_multiple_channels_writes_one_file_each(tmp_path, capsys):
    out_file = tmp_path / "cap.csv"
    code, out, err = run(["capture", "--mock", "--channels", "1,2", "-o", str(out_file)], capsys)
    assert code == 0, err
    assert (tmp_path / "cap_ch1.csv").exists()
    assert (tmp_path / "cap_ch2.csv").exists()
    assert not out_file.exists()


@pytest.mark.parametrize("channels", ["", "0", "abc", "1,1", "1,,2", "99"])
def test_capture_bad_channels(channels, tmp_path, capsys):
    code, out, err = run(["capture", "--mock", "--channels", channels, "-o", str(tmp_path / "x.npz")], capsys)
    assert code == 2
    assert "channel" in err.lower()
    assert not _stray_files(tmp_path)


def test_capture_unknown_extension(tmp_path, capsys):
    code, out, err = run(["capture", "--mock", "--channels", "1", "-o", str(tmp_path / "x.txt")], capsys)
    assert code == 2
    assert "extension" in err
    assert not _stray_files(tmp_path)


def test_capture_missing_output_dir(tmp_path, capsys):
    code, out, err = run(["capture", "--mock", "--channels", "1", "-o", str(tmp_path / "nope" / "x.npz")], capsys)
    assert code == 2
    assert "directory" in err


def test_capture_unreachable_host_leaves_no_file(tmp_path, capsys):
    out_file = tmp_path / "x.npz"
    code, out, err = run(["capture", "192.0.2.1", "--timeout", "0.3", "--channels", "1", "-o", str(out_file)], capsys)
    assert code == 1
    assert err.startswith("error:")
    assert not out_file.exists()


# ---- screenshot ------------------------------------------------------------


def test_screenshot_mock_bmp(tmp_path, capsys):
    out_file = tmp_path / "s.bmp"
    code, out, err = run(["screenshot", "--mock", "-o", str(out_file)], capsys)
    assert code == 0, err
    assert out_file.read_bytes()[:2] == b"BM"


def test_screenshot_png_has_png_magic(tmp_path, capsys):
    pytest.importorskip("PIL")
    out_file = tmp_path / "s.png"
    code, out, err = run(["screenshot", "--mock", "-o", str(out_file)], capsys)
    assert code == 0, err
    assert out_file.read_bytes()[:8] == PNG_MAGIC


def test_screenshot_png_without_pillow_is_clean_error(tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    monkeypatch.setitem(sys.modules, "PIL.Image", None)
    out_file = tmp_path / "s.png"
    code, out, err = run(["screenshot", "--mock", "-o", str(out_file)], capsys)
    assert code == 1
    assert "Pillow" in err
    assert not out_file.exists()


def test_screenshot_default_name_is_timestamped_png(tmp_path, capsys, monkeypatch):
    pytest.importorskip("PIL")
    monkeypatch.chdir(tmp_path)
    code, out, err = run(["screenshot", "--mock"], capsys)
    assert code == 0, err
    assert len(list(tmp_path.glob("screenshot_*.png"))) == 1


# ---- demo ------------------------------------------------------------------


def test_demo_prints_stats_and_ascii_plot(capsys):
    code, out, err = run(["demo"], capsys)
    assert code == 0, err
    assert "Vpp" in out
    assert "Freq" in out
    assert out.count("*") > 20  # plot drawn


def test_demo_vpp_matches_synthesized_amplitude(capsys):
    code, out, err = run(["demo", "--amplitude", "1.0"], capsys)
    assert code == 0
    line = next(line for line in out.splitlines() if line.startswith("Vpp"))
    vpp = float(line.split()[1])
    assert 1.6 < vpp < 2.4  # ~2 V peak-to-peak for 1 V amplitude


def test_demo_saves_npz(tmp_path, capsys):
    out_file = tmp_path / "demo.npz"
    code, out, err = run(["demo", "-o", str(out_file)], capsys)
    assert code == 0, err
    assert len(load_waveform(out_file).voltage) > 100


def test_demo_saves_png_plot(tmp_path, capsys):
    out_file = tmp_path / "demo.png"
    code, out, err = run(["demo", "-o", str(out_file)], capsys)
    assert code == 0, err
    assert out_file.read_bytes()[:8] == PNG_MAGIC


def test_demo_rejects_bad_signal():
    with pytest.raises(SystemExit) as exc:
        cli.main(["demo", "--signal", "bogus"])
    assert exc.value.code == 2


# ---- discover --------------------------------------------------------------


def test_discover_empty_range(capsys):
    code, out, err = run(["discover", "--cidr", "192.0.2.0/30", "--timeout", "0.2"], capsys)
    assert code == 0, err
    assert "No instruments found" in out


def test_discover_bad_cidr_is_clean_error(capsys):
    code, out, err = run(["discover", "--cidr", "not-a-cidr"], capsys)
    assert code == 1
    assert err.startswith("error:")


def test_discover_lists_hits(capsys, monkeypatch):
    fake = [{"address": "10.0.0.5", "idn": "Siglent,SDS824X HD,SN1,1.0", "manufacturer": "Siglent", "model": "SDS824X HD", "kind": "scope", "dialect": "modern"}]
    monkeypatch.setattr("scpi_control.server.discovery.discover", lambda **kw: fake)
    code, out, err = run(["discover"], capsys)
    assert code == 0
    assert "10.0.0.5" in out and "SDS824X HD" in out


# ---- plumbing --------------------------------------------------------------


def test_no_subcommand_fails_with_usage(capsys):
    code, out, err = run([], capsys)
    assert code == 2
    assert "usage" in (out + err).lower()


def test_python_dash_m_entrypoint():
    result = subprocess.run([sys.executable, "-m", "scpi_control", "idn", "--mock"], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert "Siglent" in result.stdout


def test_import_does_not_pull_optional_extras():
    code = "import sys\nimport scpi_control.cli\nbad = [m for m in ('PyQt6', 'reportlab', 'h5py', 'PIL', 'fastapi') if m in sys.modules]\nprint(bad)\nsys.exit(1 if bad else 0)\n"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_unexpected_exception_is_clean_error(capsys, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(cli, "_open_scope", boom)
    code, out, err = run(["idn", "10.0.0.1"], capsys)
    assert code == 1
    assert "kaboom" in err
    assert "Traceback" not in err


# ---- mask ------------------------------------------------------------------


def make_mask(tmp_path, capsys, volts="0.3"):
    path = tmp_path / "mask.npz"
    code, out, err = run(["mask", "create", "--mock", "--voltage-tolerance", volts, "--time-tolerance", "2e-6", "-o", str(path)], capsys)
    assert code == 0, err
    return path


def test_mask_create_then_good_signal_passes(tmp_path, capsys):
    mask = make_mask(tmp_path, capsys)
    code, out, err = run(["mask", "test", "--mock", "--mask", str(mask), "--count", "3"], capsys)
    assert code == 0, err
    assert out.count("PASS") >= 3
    assert "3/3 passed" in out


def test_mask_failure_exits_3_reports_where_and_saves_the_capture(tmp_path, capsys):
    mask = make_mask(tmp_path, capsys, volts="0.001")  # tighter than the mock's noise
    failures = tmp_path / "failures"
    code, out, err = run(["mask", "test", "--mock", "--mask", str(mask), "--count", "2", "--save-failures", str(failures)], capsys)
    assert code == 3, err
    # a fresh mock's first capture repeats the golden one; the second has new noise
    assert "[1/2]: PASS" in out and "[2/2]: FAIL" in out
    assert "from" in out and "worst" in out
    assert "1/2 passed" in out
    saved = list(failures.glob("*.npz"))
    assert len(saved) == 1
    assert len(load_waveform(saved[0]).voltage) > 100


def test_mask_from_files_needs_no_instrument(tmp_path, capsys, monkeypatch):
    golden = tmp_path / "golden.csv"
    assert run(["capture", "--mock", "-o", str(golden)], capsys)[0] == 0
    monkeypatch.setattr(cli, "_open_scope", lambda *a, **k: pytest.fail("must not connect"))
    mask = tmp_path / "mask.npz"
    code, out, err = run(["mask", "create", "--input", str(golden), "--voltage-tolerance", "0.1", "-o", str(mask)], capsys)
    assert code == 0, err
    code, out, err = run(["mask", "test", "--mask", str(mask), "--input", str(golden), str(golden)], capsys)
    assert code == 0, err
    assert "2/2 passed" in out


@pytest.mark.parametrize(
    "extra",
    [
        [],  # no source at all
        ["--mock", "--input", "x.npz"],  # two sources
        ["192.0.2.1", "--mock"],
        ["--mock", "--count", "0"],
        ["--input", "x.npz", "--count", "2"],
        ["--mock", "--channel", "99"],
    ],
)
def test_mask_test_usage_errors(extra, tmp_path, capsys):
    mask = make_mask(tmp_path, capsys)
    code, out, err = run(["mask", "test", "--mask", str(mask)] + extra, capsys)
    assert code == 2
    assert err.startswith("scpi: error:")


@pytest.mark.parametrize("flags", [["--voltage-tolerance", "-1"], ["--voltage-tolerance", "nan"], ["--voltage-tolerance", "0.1", "--time-tolerance", "-1"]])
def test_mask_create_bad_tolerance_writes_nothing(flags, tmp_path, capsys):
    code, out, err = run(["mask", "create", "--mock", "-o", str(tmp_path / "m.npz")] + flags, capsys)
    assert code == 2
    assert "tolerance" in err
    assert not _stray_files(tmp_path)


def test_mask_create_requires_npz_output(tmp_path, capsys):
    code, out, err = run(["mask", "create", "--mock", "--voltage-tolerance", "0.1", "-o", str(tmp_path / "m.csv")], capsys)
    assert code == 2
    assert "extension" in err


def test_mask_without_action_is_usage_error():
    with pytest.raises(SystemExit) as exc:
        cli.main(["mask"])
    assert exc.value.code == 2


def test_mask_missing_file_is_runtime_error_not_a_fail(tmp_path, capsys):
    code, out, err = run(["mask", "test", "--mock", "--mask", str(tmp_path / "nope.npz")], capsys)
    assert code == 1
    assert err.startswith("error:")


def test_mask_test_in_norm_mode_arms_every_capture_and_restores_the_mode(tmp_path, capsys, monkeypatch):
    mask = make_mask(tmp_path, capsys)
    scope = cli._open_scope(cli.build_parser().parse_args(["idn", "--mock"]))
    scope.trigger.mode = "NORM"
    armed = []
    real_arm = scope.trigger_single
    monkeypatch.setattr(scope, "trigger_single", lambda: (armed.append(1), real_arm()))
    monkeypatch.setattr(cli, "_open_scope", lambda *a, **k: scope)
    monkeypatch.setattr(cli, "_close", lambda s: None)
    code, out, err = run(["mask", "test", "--mock", "--mask", str(mask), "--count", "3"], capsys)
    assert code == 0, err
    assert len(armed) == 3
    assert scope.trigger.mode == "NORM"


def test_mask_failure_is_not_lost_when_a_later_capture_breaks(tmp_path, capsys):
    good = tmp_path / "good.csv"
    assert run(["capture", "--mock", "-o", str(good)], capsys)[0] == 0
    mask = tmp_path / "mask.npz"
    assert run(["mask", "create", "--input", str(good), "--voltage-tolerance", "0.1", "-o", str(mask)], capsys)[0] == 0
    bad = tmp_path / "bad.csv"
    assert run(["demo", "--amplitude", "3", "-o", str(bad)], capsys)[0] == 0
    code, out, err = run(["mask", "test", "--mask", str(mask), "--input", str(bad), str(tmp_path / "gone.csv")], capsys)
    assert code == 3
    assert "0/1 passed" in out and "stopped" in out
    assert err.startswith("error:")


@pytest.mark.parametrize("action", [["create", "--voltage-tolerance", "0.1", "-o", "m.npz"], ["test", "--mask", "m.npz"]])
def test_mask_channel_with_input_is_usage_error(action, capsys):
    code, out, err = run(["mask"] + action + ["--input", "a.npz", "--channel", "2"], capsys)
    assert code == 2
    assert "--channel" in err


def test_mask_without_a_known_channel_requires_one(tmp_path, capsys, monkeypatch):
    from scpi_control.mask import WaveformMask

    path = tmp_path / "m.npz"
    WaveformMask([0.0, 1.0], [0.0, 0.0], [1.0, 1.0], voltage_tolerance=0.5).save(path)
    monkeypatch.setattr(cli, "_open_scope", lambda *a, **k: pytest.fail("must not connect"))
    code, out, err = run(["mask", "test", "--mock", "--mask", str(path)], capsys)
    assert code == 2
    assert "--channel" in err


# ---- _acquire_fresh --------------------------------------------------------


@pytest.mark.parametrize("enabled, expected", [(False, "not enabled"), (True, "read failed")])
def test_acquire_fresh_tells_a_disabled_channel_from_a_failed_read(enabled, expected, monkeypatch):
    from types import SimpleNamespace

    from scpi_control import automation

    class EmptyCollector:
        def capture_single(self, channels):
            return {}  # what DataCollector returns after logging and swallowing an error

    monkeypatch.setattr(automation.DataCollector, "from_scope", classmethod(lambda cls, scope: EmptyCollector()))
    scope = SimpleNamespace(channel1=SimpleNamespace(enabled=enabled))
    with pytest.raises(RuntimeError, match=expected):
        cli._acquire_fresh(scope, 1)
