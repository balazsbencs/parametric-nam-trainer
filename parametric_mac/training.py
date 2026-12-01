"""Snapshot run configs and call the real parametric NAM trainer."""
from datetime import datetime, timezone
from pathlib import Path
import copy
import json
import os
import platform
import re
import sys
import uuid
import hashlib
from contextlib import redirect_stdout, redirect_stderr
from . import UPSTREAM_REV
from .checks import absolute_data, check_project, read_json
from .architectures import apply_architecture, is_film, is_dual, FILM_FACTORY
from .workflow import read_state


PAUSE_REQUEST = ".pause-training"
EPOCH_CHECKPOINT = re.compile(r"checkpoint_epoch_epoch=(\d+)(?:-v\d+)?\.ckpt")


def select_device(requested="auto"):
    import torch
    mps = hasattr(torch.backends, "mps") and torch.backends.mps.is_available()
    if requested == "mps" and not mps:
        raise ValueError("MPS is unavailable. Use CPU or native arm64 Python on an Apple Silicon Mac.")
    if requested == "cuda" and not torch.cuda.is_available():
        raise ValueError('CUDA is unavailable; choose an available device explicitly')
    if requested == "auto":
        return 'cuda' if torch.cuda.is_available() else "mps" if mps else "cpu"
    if requested not in ("mps", "cpu", "cuda"):
        raise ValueError("Choose auto, mps, cuda, or cpu.")
    return requested


def mac_learning_config(original, device, epochs=200, batch=4):
    if epochs < 1 or batch < 1:
        raise ValueError("Epochs and batch size must be positive.")
    config = copy.deepcopy(original)
    config["torch_compile"] = {"enabled": False}
    trainer = config.setdefault("trainer", {})
    trainer.update(accelerator="gpu" if device == "cuda" else device, devices=1, precision="32-true", benchmark=False,
                   max_epochs=epochs, enable_progress_bar=False, log_every_n_steps=1)
    # Do not inherit multi-device strategies or resume arguments from other machines.
    trainer.pop("strategy", None)
    config.setdefault("trainer_fit_kwargs", {}).pop("ckpt_path", None)
    for name in ("train_dataloader", "val_dataloader"):
        loader = config.setdefault(name, {})
        loader.update(batch_size=batch, num_workers=0, pin_memory=False)
        loader.pop("prefetch_factor", None)
        loader.pop("persistent_workers", None)
    # With small capture sets, dropping the final batch can create an empty loader.
    config["train_dataloader"]["drop_last"] = False
    return config


def prepare_run(directory, device="auto", epochs=200, batch=4, architecture=None, input_pad_db=None, warm_start=None, performance=None, performance_profile=None):
    directory = Path(directory).expanduser().resolve()
    state = read_state(directory)
    calibration = copy.deepcopy(state.get("playback_calibration", {}))
    if input_pad_db is not None:
        import math
        if isinstance(input_pad_db, bool) or not math.isfinite(input_pad_db) or not 0 <= input_pad_db <= 30:
            raise ValueError("Playback input pad must be between 0 and 30 dB")
        calibration = {"confirmed": True, "input_pad_db": float(input_pad_db)}
    architecture = architecture if architecture is not None else state.get("model_architecture", "auto")
    name = directory.name
    # Regenerate from the project's latest captures, even if configs were exported earlier.
    if (directory / "capture_project.json").exists():
        from .controls import load_project, model_config
        from nam.capture.export import build_data_config, build_concat_learning_config
        project = load_project(directory)
        name = project.name or name
        data = build_data_config(project)
        model = model_config(project)
        learning = build_concat_learning_config(project)
    else:
        data = read_json(directory / "data.json")
        model = read_json(directory / "model_concat.json")
        learning = read_json(directory / "learning_concat.json")
    from .transients import project_data, reserved_data
    from .input_reference import resolve_reference
    data = project_data(directory, data)
    reference = resolve_reference(directory, data)
    if reference is not None:
        if input_pad_db is not None and abs(input_pad_db-reference['input_pad_db']) > 1e-6:
            raise ValueError('Explicit input pad conflicts with the recorded input reference')
        calibration = reference
    transients = reserved_data(directory)
    if warm_start is None:
        configured = state.get('warm_start_path')
        recipe_path = directory / 'fine_tune.json'
        if configured:
            warm_start = directory / configured
        elif 'warm_start_path' not in state and recipe_path.exists():
            warm_start = directory / read_json(recipe_path)['source']
    model = apply_architecture(model, architecture)
    warm = None
    if warm_start is not None:
        if is_dual(architecture):
            raise ValueError('Choose a single matching tier for raw NAM fine-tuning')
        from .warm_start import prepare
        model, data, warm = prepare(Path(warm_start), model, data)
    from . import performance as tuning
    selected = select_device(device)
    baseline_data, baseline_model = copy.deepcopy((data, model))
    recommendation = None
    if performance_profile is not None:
        overrides = performance or {}
        if set(overrides)-{'scheduler', 'early_stopping_patience'}:
            raise ValueError('A saved recommendation controls precision, workers, windows and compilation; only learning schedule/stopping can be overridden')
        performance, recommendation = tuning.recommended(performance_profile, selected)
        performance.update(overrides)
        batch = recommendation['recommended_batch']
    settings = tuning.options(performance, selected)
    learning = mac_learning_config(learning, selected, epochs, batch)
    data, model, learning = tuning.configure(data, model, learning, settings, selected)
    report = check_project(directory, data, model)
    if not report.ok:
        raise ValueError(report.text())
    if model["net"]["name"] not in ("ConcatWaveNet", FILM_FACTORY):
        raise ValueError("This workflow supports concat and FiLM A2 models.")
    data = absolute_data(data, directory)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = directory / "outputs" / f"{stamp}-{uuid.uuid4().hex[:8]}"
    gear_type = state.get("gear_kind", "pedal")
    if gear_type not in ("pedal", "amp"):
        raise ValueError("Project gear kind must be pedal or amp.")
    out.mkdir(parents=True, exist_ok=False)
    manifest = {"upstream_revision": UPSTREAM_REV, "device": selected, "python": sys.version,
                "platform": platform.platform(), "project": str(directory), "warnings": report.warnings,
                "requested_epochs": epochs, "batch_size": batch, "playback_calibration": calibration,
                "model_architecture": architecture, "model_name": name, "gear_type": gear_type,
                "export_format": "SlimmableContainer" if is_dual(architecture) else
                                 ("ParametricWaveNet" if is_film(architecture) else "ConcatWaveNet"),
                "export_version": "0.7.0" if is_film(architecture) else "1.0.0"}
    import torch
    import nam
    manifest.update(torch_version=torch.__version__, nam_version=nam.__version__)
    if warm is not None:
        import shutil
        shutil.copyfile(warm_start, out / 'warm_start.nam')
        manifest['warm_start'] = warm
    if transients is not None:
        # Qualification inputs/targets must be separate files from both fitting
        # and epoch-selection data. Control values may overlap by design.
        fitting_paths = {str((directory / {**data.get('common', {}), **row}[key]).resolve())
                         for split in ('train', 'validation') for row in data[split]
                         for key in ('x_path', 'y_path')}
        reserved_paths = {str(Path({**transients.get('common', {}), **row}[key]).resolve())
                          for row in transients['validation'] for key in ('x_path', 'y_path')}
        if fitting_paths & reserved_paths:
            raise ValueError('Transient qualification recordings must be reserved from training and epoch validation')
        manifest['transient_validation'] = True
        (out / 'transient_validation.json').write_text(json.dumps(transients, indent=2)+'\n')
    paths = set()
    for split in ("train", "validation"):
        for entry in data[split]:
            merged = {**data.get("common", {}), **entry}
            paths.update(merged[k] for k in ("x_path", "y_path"))
    if transients is not None:
        for row in transients['validation']:
            merged = {**transients.get('common', {}), **row}
            paths.update(merged[k] for k in ('x_path', 'y_path'))
    manifest['performance'] = settings
    manifest['hardware'] = tuning.hardware(selected)
    manifest["audio_sha256"] = {path: _audio_hash(path) for path in sorted(paths)}
    manifest['performance_context'] = tuning.context(baseline_model, baseline_data, manifest)
    if recommendation is not None and recommendation.get('context') != manifest['performance_context']:
        raise ValueError('Benchmark recommendation does not match the recordings, model, losses or starting weights; benchmark this project again')
    if recommendation is not None:
        manifest['performance_profile'] = str(Path(performance_profile).resolve())
    for name, value in (("data", data), ("model", model), ("learning", learning), ("manifest", manifest)):
        (out / f"{name}.json").write_text(json.dumps(value, indent=2) + "\n")
    if is_dual(architecture):
        for tier in ("standard", "nano"):
            child = out / "tiers" / tier
            child.mkdir(parents=True)
            if transients is not None:
                (child / 'transient_validation.json').write_text(json.dumps(transients, indent=2)+'\n')
            profile = f"{'film' if is_film(architecture) else 'a2'}-{tier}"
            for name, value in (("data", data), ("model", apply_architecture(model, profile)),
                                ("learning", learning), ("manifest", {**manifest,
                                 "model_architecture": profile, "export_format":
                                 "ParametricWaveNet" if is_film(profile) else "ConcatWaveNet"})):
                (child / f"{name}.json").write_text(json.dumps(value, indent=2) + "\n")
    return out


def finish_exports(out):
    """Retain exported inference/calibration fields and add the project's gear identity."""
    from nam.capture.project import atomic_write_json
    manifest = read_json(out / "manifest.json")
    for path in out.glob("*_parametric.nam"):
        model = read_json(path)
        expected = ("ParametricWaveNet", "0.7.0") if is_film(manifest["model_architecture"]) else ("ConcatWaveNet", "1.0.0")
        if (model.get("architecture"), model.get("version")) != expected or model.get("sample_rate") != 48000:
            raise RuntimeError("Trainer export is not an Ardor-compatible 48 kHz model of the selected architecture.")
        metadata = model.setdefault("metadata", {})
        metadata.update(name=manifest["model_name"], gear_type=manifest["gear_type"])
        metadata["training_architecture"] = manifest["model_architecture"]
        atomic_write_json(path, model)


def _audio_hash(path):
    with open(path, "rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _checkpoint(run, target):
    candidates = []
    for folder in (run / "checkpoints", *run.glob("lightning_logs/version_*/checkpoints")):
        for path in folder.glob("checkpoint_epoch_*.ckpt"):
            match = EPOCH_CHECKPOINT.fullmatch(path.name)
            if match and path.is_file() and int(match[1]) + 1 < target:
                candidates.append((int(match[1]) + 1, path))
    return max(candidates, key=lambda item: (item[0], item[1].stat().st_mtime_ns), default=(0, None))


def _status(run):
    path = run / "status.json"
    return read_json(path) if path.is_file() else {}


def _phases(run, manifest):
    if is_dual(manifest.get("model_architecture")):
        return [(run / "tiers" / tier, tier.capitalize()) for tier in ("standard", "nano")]
    return [(run, "")]


def _finished_phase(run):
    state = _status(run)
    return state.get("status") == "exported" and (run / "model_parametric.nam").is_file()


def resumable_run(run):
    """Return completed and total epochs for a compatible desktop run."""
    manifest = read_json(run / "manifest.json")
    target = manifest.get("requested_epochs")
    if manifest.get("upstream_revision") != UPSTREAM_REV or type(target) is not int or _finished_phase(run):
        return None
    phases = _phases(run, manifest)
    completed = 0
    for phase, _ in phases:
        if _finished_phase(phase):
            completed += target
        else:
            completed += _checkpoint(phase, target)[0]
            break
    return (completed, len(phases) * target) if completed else None


def run_training(directory, device="auto", epochs=200, batch=4, dry_run=False, architecture=None, input_pad_db=None, warm_start=None, performance=None, performance_profile=None):
    out = prepare_run(directory, device, epochs, batch, architecture, input_pad_db, warm_start, performance, performance_profile)
    if dry_run:
        manifest = read_json(out / "manifest.json")
        print(f"Run folder: {out}", flush=True)
        print(f"Settings: {manifest['device']}, {epochs} epochs, batch {manifest['batch_size']}", flush=True)
        print("Preflight passed; configs saved. No training started.", flush=True)
        return out
    return _execute_run(out, resume=False)


def resume_training(run):
    return _execute_run(Path(run).expanduser().resolve(strict=True), resume=True)


def _execute_run(out, resume):
    import fcntl

    manifest_path = out / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("Choose a saved run folder under outputs.")
    with (out / ".training.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("This run is already training in another process.") from exc
        manifest = read_json(manifest_path)
        if resume:
            saved = resumable_run(out)
            if saved is None:
                raise ValueError("This run has no compatible checkpoint with training remaining.")
            select_device(manifest["device"])
            for path, digest in manifest["audio_sha256"].items():
                if _audio_hash(path) != digest:
                    raise ValueError(f"Training audio changed since this run started: {path}")
            print(f"Resuming after {saved[0]} of {saved[1]} epochs.", flush=True)

        request = out / PAUSE_REQUEST
        request.unlink(missing_ok=True)
        print(f"Run folder: {out}", flush=True)
        print(f"Settings: {manifest['device']}, {manifest['requested_epochs']} epochs, "
              f"batch {manifest['batch_size']}", flush=True)
        try:
            paused = _run_phases(out, manifest, request, resume)
            if not paused:
                from .playback import qualify_run
                qualify_run(out)
            return out
        finally:
            request.unlink(missing_ok=True)


def _run_phases(out, manifest, request, resume):
    from nam.capture.project import atomic_write_json

    phases = _phases(out, manifest)
    epochs = manifest["requested_epochs"]
    dual = len(phases) > 1
    if dual:
        atomic_write_json(out / "status.json", {"status": "running"})
    try:
        for index, (phase, tier) in enumerate(phases):
            if resume and _finished_phase(phase):
                continue
            if tier:
                print(f"Training tier: {tier} · {epochs} epochs", flush=True)
            checkpoint = _checkpoint(phase, epochs)[1] if resume else None
            paused = _train_prepared(phase, tier, index * epochs, len(phases) * epochs,
                                     checkpoint=checkpoint, pause_request=request)
            if paused or (index + 1 < len(phases) and request.is_file()):
                completed = index * epochs + (paused or epochs)
                atomic_write_json(out / "status.json", {"status": "paused", "completed_epochs": completed,
                                                        "total_epochs": len(phases) * epochs})
                print(f"Training paused after epoch {completed}.", flush=True)
                return True
        if dual:
            from .bundle import bundle_a2
            bundle_a2(out / "tiers/standard/model_parametric.nam", out / "tiers/nano/model_parametric.nam",
                      out / "model_parametric.nam")
            metrics = {tier.lower(): read_json(phase / "metrics.json") for phase, tier in phases}
            atomic_write_json(out / "metrics.json", {"tiers": metrics})
            atomic_write_json(out / "status.json", {"status": "exported"})
            print(f"Model exported: {out / 'model_parametric.nam'} · Standard + Nano", flush=True)
    except BaseException as exc:
        atomic_write_json(out / "status.json", {"status": "failed_or_interrupted", "error": str(exc)})
        raise
    finally:
        if dual:
            with (out / "training.log").open("w") as combined_log:
                for phase, tier in phases:
                    log = phase / "training.log"
                    if log.is_file():
                        combined_log.write(f"\n{tier}\n")
                        with log.open() as source:
                            combined_log.writelines(source)
    return False


def _train_prepared(out, tier="", epoch_offset=0, total_epochs=None, *, checkpoint=None, pause_request=None):
    os.environ.setdefault("MPLBACKEND", "Agg")
    from nam.train import parametric as trainer_module
    from nam.capture.project import atomic_write_json
    import pytorch_lightning as pl

    learning = read_json(out / "learning.json")
    if checkpoint is not None:
        learning.setdefault("trainer_fit_kwargs", {})["ckpt_path"] = str(checkpoint)

    class Progress(pl.Callback):
        pause_epoch = None

        def on_train_epoch_start(self, trainer, module):
            print(f"Epoch {epoch_offset + trainer.current_epoch + 1}/{total_epochs or trainer.max_epochs} started"
                  + (f" · {tier}" if tier else ""), flush=True)

        def on_train_batch_end(self, trainer, module, outputs, batch, batch_idx):
            if (batch_idx + 1) % 25 == 0:
                print(f"Epoch {trainer.current_epoch + 1}: {batch_idx + 1}/{trainer.num_training_batches} batches", flush=True)

        def on_train_epoch_end(self, trainer, module):
            metrics = []
            saved_metrics = {"epoch": trainer.current_epoch + 1}
            for key in ("ESR", "MSE", "val_loss"):
                value = trainer.callback_metrics.get(key)
                if value is not None:
                    number = float(value.detach().cpu()) if hasattr(value, 'detach') else float(value)
                    metrics.append(f"{key}={number:.6g}")
                    # JSON has no infinity/NaN; preserve only meaningful measurements.
                    import math
                    if math.isfinite(number):
                        saved_metrics[key] = number
            atomic_write_json(out / "metrics.json", saved_metrics)
            if pause_request is not None and pause_request.is_file():
                self.pause_epoch = trainer.current_epoch + 1
                if self.pause_epoch < trainer.max_epochs:
                    trainer.should_stop = True
            print(f"Epoch {epoch_offset + trainer.current_epoch + 1} finished. "
                  + (f"{tier}: " if tier else "") + ", ".join(metrics), flush=True)

    class Tee:
        def __init__(self, console, logfile):
            self.console, self.logfile = console, logfile

        def write(self, value):
            self.logfile.write(value)
            self.console.write(value)
            return len(value)

        def flush(self):
            self.logfile.flush()
            self.console.flush()

        def isatty(self):
            return False

    # This pinned trainer builds callbacks internally. Add progress without modifying
    # its source or replacing checkpoint/validation callbacks. Restore after the run.
    atomic_write_json(out / "status.json", {"status": "running"})
    create_callbacks = trainer_module._create_parametric_callbacks
    original_export = trainer_module._export_parametric
    if is_film(read_json(out / "manifest.json")["model_architecture"]):
        from .film import FiLMA2, export_film
        def export_model(model, *args, **kwargs):
            return (export_film if isinstance(model, FiLMA2) else original_export)(model, *args, **kwargs)
        trainer_module._export_parametric = export_model
    manifest = read_json(out / 'manifest.json')
    class WarmStart(pl.Callback):
        def on_fit_start(self, trainer, module):
            # Lightning restores the optimizer/checkpoint after model construction;
            # never overwrite a restored checkpoint on resume.
            if learning.get("trainer_fit_kwargs", {}).get("ckpt_path"):
                return
            from .warm_start import initialize
            initialize(trainer_module._get_parametric_net(module), out / 'warm_start.nam',
                       manifest['warm_start']['source_sha256'])
            print('Initialized fine-tuning from the raw NAM; targets retain raw recording units.', flush=True)
    progress = Progress()
    callbacks = [progress, *([WarmStart()] if manifest.get('warm_start') else [])]
    patience = manifest.get('performance', {}).get('early_stopping_patience', 0)
    if patience:
        callbacks.append(pl.callbacks.EarlyStopping(monitor='val_loss', mode='min',
                         patience=patience, min_delta=1e-5, check_finite=True))
    def configure_callbacks(*args, **kwargs):
        original = create_callbacks(*args, **kwargs)
        for callback in original:
            if isinstance(callback, pl.callbacks.ModelCheckpoint):
                # Write the restart checkpoint at epoch end even with sparse validation.
                if pause_request is not None and callback.filename == "checkpoint_epoch_{epoch:04d}":
                    callback._save_on_train_epoch_end = True
                # Preserve best-checkpoint history across Lightning logger versions.
                if checkpoint is not None:
                    callback.dirpath = str(checkpoint.parent)
        return [*original, *callbacks]

    trainer_module._create_parametric_callbacks = configure_callbacks
    try:
        with (out / "training.log").open("a" if checkpoint else "w", buffering=1) as logfile:
            from .performance import runtime
            with runtime(manifest['device']), redirect_stdout(Tee(sys.stdout, logfile)), redirect_stderr(Tee(sys.stderr, logfile)):
                if checkpoint is not None:
                    print(f"\nResuming from {checkpoint.name}", flush=True)
                trainer_module.main(read_json(out / "data.json"), read_json(out / "model.json"),
                                    learning, out, no_show=True, make_plots=False)
        if not (out / "model_parametric.nam").is_file():
            raise RuntimeError("Trainer ended without model_parametric.nam. Inspect checkpoints and the log.")
        finish_exports(out)
        if progress.pause_epoch is not None and progress.pause_epoch < learning["trainer"]["max_epochs"]:
            saved, _ = _checkpoint(out, learning["trainer"]["max_epochs"])
            if saved != progress.pause_epoch:
                raise RuntimeError("The epoch checkpoint could not be saved.")
            atomic_write_json(out / "status.json", {"status": "paused", "completed_epochs": saved,
                                                    "total_epochs": learning["trainer"]["max_epochs"]})
            return saved
        atomic_write_json(out / "status.json", {"status": "exported"})
        print(f"Model exported: {out / 'model_parametric.nam'}", flush=True)
        print("Evaluate held-out ESR and listen before treating this model as finished.", flush=True)
        return None
    except BaseException as exc:
        atomic_write_json(out / "status.json", {"status": "failed_or_interrupted", "error": str(exc)})
        raise
    finally:
        trainer_module._create_parametric_callbacks = create_callbacks
        trainer_module._export_parametric = original_export
