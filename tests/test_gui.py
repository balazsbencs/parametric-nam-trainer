"""Native Qt integration in an isolated process, like the shipped launcher."""
import os
import subprocess
import sys
import pytest
from parametric_mac.checks import read_json
from parametric_mac.training import resumable_run, resume_training
from test_workflow import project, save_native_project

SCRIPT = '''
from parametric_mac import device_rates
device_rates._live_halves = lambda: []
import sys, hashlib, shutil, json
from types import SimpleNamespace
from pathlib import Path
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from PySide6.QtCore import Qt
from nam.capture.project import save_project, QAModel
from parametric_mac import gui
from parametric_mac.ui import project_io
from parametric_mac.workflow import read_state
from parametric_mac.gui import MacWindow
app = QApplication([])
window = MacWindow()
window.show()
app.processEvents()
assert window.font().family() == 'Geist'
from parametric_mac.ui.shell import STEPS
assert window.pages.count() == len(STEPS)
assert not window.train_button.isEnabled()
assert not window.capture_next_button.isEnabled()
assert window.quality_cards[1].selected and window._quality == 2
assert window.model_architecture.currentData() == 'a2-dual'
assert window.effort_label.text().startswith('~40 recordings')
window.project_dir = Path(sys.argv[1])
# This legacy test fixture deliberately uses a short, non-A2 network.
window.model_architecture.setCurrentIndex(window.model_architecture.findData('auto'))
window.go_to_step("train")
window._start('check')
assert window.process is not None
assert not window.train_button.isEnabled()
assert not window.new_button.isEnabled()
assert not window.model_architecture.isEnabled()
window.go_to_step("listen")
assert window.current_step() == "listen"
assert all(b.isEnabled() for b in window.top_bar.step_bar.buttons())
for _ in range(400):
    if window.process is None:
        break
    QTest.qWait(50)
assert window.process is None, window.train_log.toPlainText()
assert 'Ready for training.' in window.train_log.toPlainText()
assert window.train_button.isEnabled()
assert window.new_button.isEnabled()
assert not window.stop_button.isEnabled()
assert window.model_architecture.isEnabled()
# Failure disclosure follows actual visibility, and the first click collapses it.
root = Path(sys.argv[1])
window.project_dir = root / 'missing-project'
window.go_to_step("train")
window._start('check')
for _ in range(400):
    if window.process is None:
        break
    QTest.qWait(50)
assert window.process is None
assert window.train_log_toggle.isChecked()
assert window.train_log.isVisible()
QTest.mouseClick(window.train_log_toggle, Qt.LeftButton)
assert not window.train_log_toggle.isChecked()
assert not window.train_log.isVisible()
window.project_dir = root
# Creating a native manifest automatically copies verified excitation files.
root = Path(sys.argv[1])
assets = root / 'assets'
assets.mkdir()
for name in ('inputTrunc.wav', 'validation.wav'):
    shutil.copy2(root / 'input.wav', assets / name)
project_io.FILES = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in assets.iterdir()}
fresh = root / 'native-project'
fresh.mkdir()
window._create_project(fresh, assets)
assert (fresh / 'input_train.wav').is_file()
window.model_architecture.setCurrentIndex(window.model_architecture.findData('a2-nano'))
assert read_state(fresh)['model_architecture'] == 'a2-nano'
window._open_project(fresh)
assert window.model_architecture.currentData() == 'a2-nano'
window.model_architecture.setCurrentIndex(window.model_architecture.findData('film-dual'))
assert '16 continuous controls' in window.architecture_hint.text()
assert 'each gets the selected number of epochs' in window.architecture_hint.text()
window._open_project(fresh)
assert window.model_architecture.currentData() == 'film-dual'
original_export = window._export_configs
window._export_configs = lambda architecture, writer: writer(window.project, window.project_dir)
window._on_export_concat_configs()
window._export_configs = original_export
assert json.loads((fresh / 'model_concat.json').read_text())['net']['name'] == 'parametric_mac.film.init_film'
assert window.export_concat_button.text() == 'Export training configs'
window.model_architecture.setCurrentIndex(window.model_architecture.findData('film-nano'))
assert 'selected model size' in window.architecture_hint.text()
window.model_architecture.setCurrentIndex(window.model_architecture.findData('auto'))
window._select_level(0)
assert window.n_train_spin.value() == 8
assert window.knob_table.item(0, 3).text() == '2.0'
window._commit_plan()
assert len(window.project.entries) == 14  # an LHS setting already covers a boundary
assert window.current_step() == "record"
assert not window.capture_next_button.isEnabled()  # no route proof
assert not window.loopback_check.isChecked()
# A known route-test result allows recording only after setup confirmations;
# invalidating the setup removes readiness. No audio hardware is driven here.
window._has_device = lambda: True
window._device_sample_rate = lambda: 48000
window.wire_check.setChecked(True)
route = SimpleNamespace(ok=True, loopback_failed=False, loopback_used=False,
    loopback_disagreement=False, crosscheck=None, peak=-16,
    latency=SimpleNamespace(delay=17, peak_delay=17.0))
window._on_route_test_success(route)
assert window._route_ready()
window.wire_check.setChecked(False)
assert not window._route_ready()
window.wire_check.setChecked(True)
# Record only captures the shown setting: a different entry is shown first, never recorded blind.
window._shown_entry = window.project.entries[1]
window._begin_capture(window.project.entries[0])
assert window._worker is None
assert window._shown_entry is window.project.entries[0]
# Manual sampling is visibly custom; the slider restores complete defaults.
window.n_train_spin.setValue(9)
assert window._quality is None and not any(c.selected for c in window.quality_cards)
window._select_level(2)
assert window.n_train_spin.value() == 30
window._commit_plan()
assert len(window.project.entries) == 40
entry = window.project.entries[0]
entry.status = 'captured'
entry.delay = 0
path = fresh / entry.y_path
path.parent.mkdir(parents=True, exist_ok=True)
shutil.copy2(root / 'input.wav', path)
save_project(window.project, fresh)
window._on_capture_success(QAModel(peak=-16, messages=[]))
assert not any(c.isEnabled() for c in window.quality_cards)
assert not window.plan_advanced.isEnabled()
assert not window.separate_button.isHidden()
labels = [(e.params, e.y_path) for e in window.project.entries]
window._open_project(fresh)
assert [(e.params, e.y_path) for e in window.project.entries] == labels
assert not any(c.isEnabled() for c in window.quality_cards)
assert window._quality == 2
assert window._workflow['plan_locked']
window.epochs.setValue(7)
assert not any(card.selected for card in window.mode_cards)
window.mode_cards[0].clicked.emit()
assert window.epochs.value() == 1 and window.mode_cards[0].selected
window.mode_cards[1].clicked.emit()
assert window.epochs.value() == 200 and window.mode_cards[1].selected
window.mode_cards[0].clicked.emit()
assert window.epochs.value() == 1
# Opening a run shows its saved metrics and remembers listening per run.
run = fresh / 'outputs' / 'example-run'
run.mkdir(parents=True)
(run / 'manifest.json').write_text('{}')
(run / 'status.json').write_text('{"status":"exported"}')
(run / 'model_parametric.nam').write_text('{}')
(run / 'metrics.json').write_text('{"epoch":2,"ESR":0.031}')
window.go_to_step("listen")
assert '0.031' in window.review_metric.text()
(run / 'metrics.json').write_text('{"tiers":{"standard":{"epoch":2,"ESR":0.021},"nano":{"epoch":2,"ESR":0.041}}}')
window._show_run()
assert 'Standard: last validation ESR 0.021' in window.review_metric.text()
assert 'Nano: last validation ESR 0.041' in window.review_metric.text()
assert not window.save_model_button.isEnabled()
assert 'qualified playback' in window.qualification_status.text().lower()
window.playback_pad.setValue(12)
window.playback_confirm.setChecked(True)
assert json.loads((fresh / 'workflow.json').read_text())['playback_calibration'] == {'confirmed': True, 'input_pad_db': 12.0}
assert window.qualify_button.isEnabled()
window._open_project(fresh)
assert window.playback_pad.value() == 12 and window.playback_confirm.isChecked()

(run / "playback").mkdir(exist_ok=True)
(run / "playback/model_playback.nam").write_text("{}")
(run / "playback/qualification.json").write_text(json.dumps({"passed": True, "policy": {"version": 3}, "transients": {"passed": True}, "model_sha256": hashlib.sha256((run / "playback/model_playback.nam").read_bytes()).hexdigest()}))
window._show_run()
assert window.save_model_button.isEnabled()
(run / 'playback/model_playback.nam').write_text('{"changed":true}')
window._show_run()
assert not window.save_model_button.isEnabled()
(run / 'playback/model_playback.nam').write_text('{}')
window._show_run()
for check in window.listen_checks:
    check.setChecked(True)
assert json.loads((run / 'review.json').read_text())['listened']
window._refresh_runs()
assert all(check.isChecked() for check in window.listen_checks)
# New project cannot overwrite existing captures, even via the private entry point.
try:
    window._create_project(fresh, assets)
    raise AssertionError('existing folder overwritten')
except ValueError:
    pass
assert path.is_file()
# Control editing works without entering comma-separated names or editing JSON.
window.close()
window = MacWindow()
window.show()
second = root / 'amp-project'
second.mkdir()
window._create_project(second, assets)
from PySide6.QtWidgets import QFormLayout, QLineEdit, QPlainTextEdit, QDialog, QDialogButtonBox
from PySide6.QtCore import QTimer, Qt
from parametric_mac.controls import SwitchSpec, load_project
assert all(f.fieldGrowthPolicy() == QFormLayout.AllNonFixedFieldsGrow for f in window.findChildren(QFormLayout))
assert all(f.formAlignment() == (Qt.AlignLeft | Qt.AlignTop) for f in window.findChildren(QFormLayout))
QTest.mouseClick(window.control_editor.add_knob, Qt.LeftButton)
assert len(window.control_editor.controls) == 3
window.control_editor.remove(2)
assert len(window.control_editor.controls) == 2
window._use_starter(True)
assert len(window.control_editor.controls) == 7
assert isinstance(window.control_editor.controls[-1], SwitchSpec)
assert window.gear_kind.currentText() == 'Amp'
assert window.amp_warning.text().startswith("Never connect the amp's speaker output")
assert len(load_project(second).knob_specs()) == 7  # saved draft
window._open_project(second)
assert len(window.control_editor.controls) == 7
assert window.gear_kind.currentText() == 'Amp'
# Edit a named switch through its properties dialog.
def save_positions():
    dialog = window.findChild(QDialog)
    dialog.findChild(QPlainTextEdit).setPlainText('Normal\\nBright\\nBrighter')
    QTest.mouseClick(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Save), Qt.LeftButton)
QTimer.singleShot(20, save_positions)
window.control_editor.edit(6)
assert window.control_editor.controls[-1].enum_names == ('Normal', 'Bright', 'Brighter')
window._select_level(0)
window._commit_plan()
assert {(e.params['Bright']) for e in window.project.entries_for_split('validation')} == {0, 1, 2}
window._open_project(second)
assert window.project.knob_specs()[-1].enum_names == ('Normal', 'Bright', 'Brighter')
assert 'Normal' in window.target_label.text() or 'Bright' in window.target_label.text()
assert 'Bright: 0' not in window.target_label.text()
# Larger knob counts remain practical to edit and preview.
for i in range(17):
    window.control_editor.add_control()
assert len(window.control_editor.controls) == 24
assert window._preview is not None
assert len(window._preview.entries) < 5000
# A Gear edit drops a plan without takes; commit the 24-control plan again, as a user would.
assert not window.project.entries
window._commit_plan()
assert window.project.entries
assert not window.control_editor.add_knob.isEnabled()
# Geometry must work with larger layouts, not just the data pipeline.
window.resize(800, 680)
for stage in ("gear", "connect", "record", "train", "listen"):
    window.go_to_step(stage)
    QTest.qWait(80)
    page = window.pages.currentWidget()
    page = page.currentWidget() if hasattr(page, "currentWidget") else page  # Record holds two states
    assert page.horizontalScrollBar().maximum() == 0, (stage, page.widget().size())
    if stage == "gear":
        assert window.control_editor.scroll.verticalScrollBar().maximum() > 0
        assert all(field.height() >= 34 for field in window.control_editor.rows.findChildren(QLineEdit))
    if stage == "train":
        assert window.architecture_hint.height() >= window.architecture_hint.heightForWidth(window.architecture_hint.width())
        assert window.mode_cards[0].height() >= window.mode_cards[0].minimumSizeHint().height()
    if stage == "record":
        import math
        assert window.knob_targets.height() >= window.knob_targets.required_height() > 0
        assert window.capture_hint.y() >= window.knob_targets.y() + window.knob_targets.height()
        next_target = window._next_pending_entry()
        from parametric_mac.controls import format_controls
        assert window.target_label.text() == format_controls(next_target.params, window.project.knob_specs())
window.resize(1140, 900)
window.go_to_step("train")
QTest.qWait(80)
assert window.architecture_hint.height() >= window.architecture_hint.heightForWidth(window.architecture_hint.width())
assert window.mode_cards[0].height() >= window.mode_cards[0].minimumSizeHint().height()
window.close()
app.processEvents()
print('GUI workflow check passed')
'''


def test_gui_workflow_and_job_controls(project, tmp_path):
    env = {**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
           'PARAMETRIC_SETTINGS_DIR': str(tmp_path / 'settings'), 'PARAMETRIC_PROJECTS_ROOT': str(tmp_path / 'projects')}
    result = subprocess.run([sys.executable, '-c', SCRIPT, str(project)],
                            env=env, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'GUI workflow check passed' in result.stdout


PAUSE_RESUME_SCRIPT = """
import sys
from parametric_mac import device_rates
device_rates._live_halves = lambda: []
from pathlib import Path
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from parametric_mac.gui import MacWindow

def wait_until(predicate):
    for _ in range(6000):
        if predicate():
            return
        QTest.qWait(10)
    raise AssertionError(window.train_log.toPlainText())

app = QApplication([])
window = MacWindow()
window.resize(800, 680)
window.show()
window._open_project(Path(sys.argv[1]))
window.go_to_step("train")
mode, architecture = sys.argv[2:]
total = 6 if architecture == "a2-dual" else 3
pause_at = 4 if architecture == "a2-dual" else 1
if mode == "pause":
    window.model_architecture.setCurrentIndex(window.model_architecture.findData(architecture))
    window.device.setCurrentIndex(window.device.findData("cpu"))
    window.epochs.setValue(3)
    window.batch.setValue(2)
    assert window.train_button.isEnabled()
    window.train_button.click()
    wait_until(window.pause_button.isVisible)
    if pause_at > 1:
        wait_until(lambda: len(window._epoch_started) >= pause_at)
    window.pause_button.click()
    assert "Pausing after this round" in window.status_label.text()
    wait_until(lambda: window.process is None)
    assert f"Paused after {pause_at} of {total} rounds" in window.status_label.text(), window.train_log.toPlainText()
    assert window.resume_button.isEnabled()
else:
    assert window.resume_panel.isVisible()
    assert f"{pause_at}/{total} rounds" in window.resume_runs.currentText()
    assert window.pages.currentWidget().horizontalScrollBar().maximum() == 0
    window.epochs.setValue(1)  # Resume uses the original target.
    window.resume_button.click()
    wait_until(lambda: window.process is None)
    log = window.train_log.toPlainText()
    assert "Restored all states from the checkpoint" in log, log
    assert f"Epoch 1/{total} started" not in log, log
    assert f"Epoch {pause_at + 1}/{total} started" in log, log
    assert f"Epoch {total} finished." in log, log
    assert "Training finished" in window.status_label.text(), log
    assert window.resume_panel.isHidden()
assert window.close()
"""


@pytest.mark.parametrize("architecture", ["auto", "a2-dual"])
def test_pause_and_resume_after_reopening(project, architecture):
    import torch

    save_native_project(project)
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "OMP_NUM_THREADS": "2"}
    command = [sys.executable, "-c", PAUSE_RESUME_SCRIPT, str(project)]
    paused = subprocess.run([*command, "pause", architecture], env=env, capture_output=True, text=True, timeout=90)
    assert paused.returncode == 0, paused.stdout + paused.stderr
    run, = (project / "outputs").iterdir()
    dual = architecture == "a2-dual"
    total = 6 if dual else 3
    pause_at = 4 if dual else 1
    assert resumable_run(run) == (pause_at, total)
    phase = run / "tiers" / "nano" if dual else run
    checkpoint, = phase.glob("lightning_logs/version_*/checkpoints/checkpoint_epoch_epoch=0000.ckpt")
    if dual:
        assert not (run / "model_parametric.nam").exists()
        standard_log = run / "tiers" / "standard" / "training.log"
        completed_standard = standard_log.read_bytes()
    first = torch.load(checkpoint, map_location="cpu", weights_only=True)
    assert read_json(run / "status.json") == {"status": "paused", "completed_epochs": pause_at, "total_epochs": total}
    original_config = (run / "learning.json").read_bytes()

    wav = project / "train-0.wav"
    original_audio = wav.read_bytes()
    wav.write_bytes(original_audio + b"changed")
    with pytest.raises(ValueError, match="Training audio changed"):
        resume_training(run)
    assert read_json(run / "status.json")["status"] == "paused"
    wav.write_bytes(original_audio)

    resumed = subprocess.run([*command, "resume", architecture], env=env, capture_output=True, text=True, timeout=90)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert list((project / "outputs").iterdir()) == [run]
    assert (run / "learning.json").read_bytes() == original_config
    assert read_json(run / "status.json")["status"] == "exported"
    assert read_json(run / "model_parametric.nam")["architecture"] == (
        "SlimmableContainer" if dual else "ConcatWaveNet")
    assert read_json(phase / "metrics.json")["epoch"] == 3
    if dual:
        assert standard_log.read_bytes() == completed_standard
    last_path, = checkpoint.parent.glob("checkpoint_epoch_epoch=0002.ckpt")
    last = torch.load(last_path, map_location="cpu", weights_only=True)
    assert last["global_step"] == 3 * first["global_step"]
    first_state = next(iter(first["optimizer_states"][0]["state"].values()))
    last_state = next(iter(last["optimizer_states"][0]["state"].values()))
    assert last_state["step"].item() == 3 * first_state["step"].item()
    assert last["lr_schedulers"][0]["last_epoch"] == first["lr_schedulers"][0]["last_epoch"] + 2
