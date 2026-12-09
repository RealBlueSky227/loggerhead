from __future__ import annotations

import copy
import logging
import math
import signal
import sqlite3
import statistics
import threading
import time
import uuid
from contextlib import nullcontext
from dataclasses import asdict, fields, replace
from pathlib import Path
from typing import Any

from .ato import ATOManager
from .config import (
    MAX_MANUAL_PRIME_STEPS_PER_SECOND,
    MIN_MANUAL_PRIME_STEPS_PER_SECOND,
    AppConfig,
    EquipmentProfile,
    SensePortDevice,
    SensePortProfile,
    StepperProfile,
    WaterLevelSensorProfile,
    _migrate_raw_config,
    apply_config_migrations,
    from_dict,
    load_config,
    materialized_analog_sensors,
    materialized_temperature_sensors,
    materialized_water_level_sensors,
    save_config,
    sensor_runtime_profiles,
    validate_config,
)
from .controllers import AlertEvaluator, ATOController, ThermalController
from .database import TelemetryStore
from .dosing import DosingManager
from .drivers import (
    TMC2209UART,
    ADS1115AnalogReader,
    BinaryLevelSensor,
    Buzzer,
    EzoPHSensor,
    HardwareFault,
    HardwareUnavailable,
    HostHealthMonitor,
    HydrosPulseReader,
    HydrosSkimmerClassifier,
    HydrosTripleClassifier,
    KasaHS300Client,
    MCP23017RelayBoard,
    StepperPulseEngine,
    TemperatureReader,
)
from .hardware import (
    RELAYS,
    SENSE_PORTS,
    AlarmPriority,
    DiagnosticHalt,
    EquipmentDriver,
    LevelState,
    TemperatureDriver,
    WaterLevelDriver,
    require_stepper,
)
from .notifications import HomeAssistantNotifier, MQTTHomeAssistantBridge, NotificationLimiter, TelegramNotifier
from .performance import PerformanceMonitor, measured
from .sensor_workers import SensorReadResult, SensorWorker, SensorWorkerSnapshot, SensorWorkerSpec
from .state import AlarmState, EquipmentState, SensorHealth, SensorReading, StateStore
from .web import DashboardServer

LOGGER = logging.getLogger(__name__)


class LoggerheadService:
    """Long-running aquarium controller service.

    Implements SRS 1.1, 1.2, 2.4, 5.1, 5.4.1, 6.1, 6.2, 6.3, and the orchestration
    path for all hardware/control subsystems.
    """

    MANUAL_PRIME_LIMIT_REASONS = {"max_seconds", "max_steps"}
    MANUAL_PRIME_LIMIT_CHIRP_SECONDS = 0.15
    SENSOR_WORKER_STOP_TIMEOUT_SECONDS = 15.0
    ATO_LEVEL_MAX_POLL_SECONDS = 1.0

    def __init__(self, config_path: Path, data_dir: Path, *, simulation: bool = False) -> None:
        self.config_path = config_path
        self.data_dir = data_dir
        self.simulation = simulation
        self.performance = PerformanceMonitor()
        self.config = load_config(config_path)
        self.store = TelemetryStore(data_dir / "loggerhead.sqlite3", max_points_default=self.config.plot_max_points)
        self._state_lock = threading.RLock()
        self.state_store = StateStore(data_dir / "state.json", state_lock=self._state_lock)
        self.state = self.state_store.load()
        # Old Linux disk readings held filesystem blocks, with unknown block
        # size. Keep their plot history and retire the persisted live cards.
        for key in ("health_disk_used", "health_disk_available"):
            self.state.readings.pop(key, None)
        self.buzzer = Buzzer(frequency_hz=self.config.buzzer.frequency_hz, simulation=simulation)
        self.relay_board = MCP23017RelayBoard(simulation=simulation)
        self.analog_reader = ADS1115AnalogReader(simulation=simulation)
        self.temperature_reader = TemperatureReader(simulation=simulation)
        self.ph_sensor = EzoPHSensor(simulation=simulation)
        self.uart = TMC2209UART(simulation=simulation)
        self.stepper_engine = StepperPulseEngine(self.uart, self.relay_board, simulation=simulation)
        for profile in self.config.steppers:
            self.stepper_engine.configure_driver(
                require_stepper(profile.assignment),
                microsteps=profile.microsteps,
                stallguard_threshold=profile.stallguard_threshold,
                direction_high=profile.direction_high,
            )
        self.health = HostHealthMonitor()
        self.telegram = TelegramNotifier(self.config.telegram)
        self.ha_notifier = HomeAssistantNotifier(self.config.home_assistant_notify)
        self.mqtt = MQTTHomeAssistantBridge(self.config.mqtt)
        self.mqtt.set_command_handler(self.handle_mqtt_command)
        self.notifications = NotificationLimiter()
        self._stop = threading.Event()
        self._stop_lock = threading.RLock()
        self._stopped = False
        self._prime_lock = threading.RLock()
        self._motion_owner: tuple[str, str] | None = None
        self._equipment_io_lock = threading.RLock()
        self._equipment_io_locks: dict[tuple[str, str, str], threading.RLock] = {}
        self._config_write_lock = threading.RLock()
        self._prime_results: dict[str, dict[str, Any]] = {}
        self._prime_pending: set[str] = set()
        self._threads: list[threading.Thread] = []
        self._stepper_diagnostics: dict[str, dict[str, Any]] = {}
        self._diagnostics_lock = threading.Lock()
        self._prime_stop: dict[str, threading.Event] = {}
        self._prime_threads: dict[str, threading.Thread] = {}
        self._restart_suppressed_alarm_ids = self._active_audible_alarm_ids()
        self._level_since: dict[str, float] = {}
        self._sensor_next_due: dict[str, float] = {}
        self._sensor_worker_lock = threading.RLock()
        self._sensor_workers: dict[str, SensorWorker] = {}
        self._sensor_workers_started = False
        self._sensor_last_applied_attempt: dict[str, float] = {}
        self._i2c_lock = threading.RLock()
        self._gpio_lock = threading.RLock()
        self._hydros: dict[str, HydrosTripleClassifier] = {}
        self._hydros_readers: dict[str, HydrosPulseReader] = {}
        self._binary_readers: dict[str, BinaryLevelSensor] = {}
        self._kernel_one_wire_pins: set[int] = set()
        self._rebuild_sensor_runtime()
        self._last_polled_log = 0.0
        self._clear_transient_stepper_state()
        self._retire_manual_prime_limit_alarms()
        self._invalidate_configured_sensor_readings_on_startup()
        self._save_state()
        self.buzzer.stop()
        self._restore_equipment_defaults()
        self.dosing = DosingManager(self)
        self.ato = ATOManager(self)
        self._save_state()

    def run(self, *, host: str = "0.0.0.0", port: int = 8080) -> None:
        LOGGER.info("Starting Loggerhead on %s:%s", host, port)
        self._notify("Loggerhead", "Loggerhead aquarium controller started.")
        server = DashboardServer(self, host=host, port=port)
        self._start_sensor_workers()
        self.dosing.start()
        self.ato.start()
        self._threads = [
            threading.Thread(target=self._poll_loop, name="loggerhead-poll", daemon=True),
            threading.Thread(target=server.serve_forever, name="loggerhead-web", daemon=True),
            threading.Thread(target=self._diagnostics_loop, name="loggerhead-diagnostics", daemon=True),
        ]
        for thread in self._threads:
            thread.start()
        signal.signal(signal.SIGTERM, lambda *_: self._stop.set())
        signal.signal(signal.SIGINT, lambda *_: self._stop.set())
        shutdown_error: HardwareFault | None = None
        try:
            while not self._stop.is_set():
                time.sleep(0.25)
        finally:
            try:
                self.stop()
            except HardwareFault as exc:
                shutdown_error = exc
                LOGGER.critical("Loggerhead shutdown completed with hardware fault: %s", exc)
            finally:
                server.shutdown()
                self.mqtt.close()
                self._save_state()
            if shutdown_error is not None:
                raise shutdown_error

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopped:
                return
            LOGGER.info("Loggerhead shutdown starting.")
            self._stop.set()
            with self._prime_lock:
                for event in self._prime_stop.values():
                    event.set()
            self.stepper_engine.request_stop()
            errors: list[Exception] = []
            for name, action in (
                ("ATO actuators", self.ato.stop),
                ("stepper engine", self.stepper_engine.shutdown),
                ("stepper ENN disable", self.relay_board.disable_all_steppers),
                ("dosing worker", self.dosing.stop),
                ("sensor workers", self._stop_sensor_workers_checked),
                ("sensor callbacks", self._close_sensor_readers),
                ("buzzer", self.buzzer.stop),
            ):
                LOGGER.info("Shutdown phase: %s.", name)
                try:
                    action()
                except Exception as exc:
                    errors.append(exc)
                    LOGGER.critical("Hardware shutdown action failed during %s: %s", name, exc)
            LOGGER.info("Shutdown phase: waiting for priming workers.")
            for stepper_id, thread in self._prime_threads_snapshot().items():
                if thread is threading.current_thread() or thread.ident is None:
                    continue
                thread.join(timeout=2.0)
                if thread.is_alive():
                    message = f"Manual priming thread {stepper_id} did not stop within timeout."
                    errors.append(HardwareFault(message))
                    LOGGER.critical(message)
            self._clear_transient_stepper_state()
            self._save_state()
            self._stopped = True
            LOGGER.info("Loggerhead shutdown complete.")
            if errors:
                raise HardwareFault(f"Loggerhead shutdown could not verify all actuators disabled: {errors[0]}") from errors[0]

    @measured("status")
    def status(self) -> dict[str, Any]:
        dosing = self.dosing.snapshot()
        ato = self.ato.snapshot()
        with self._prime_lock:
            calibrations = copy.deepcopy({key: value for key, value in self._prime_results.items() if value["purpose"] == "calibration"})
        with self._state_lock:
            snapshot = {
                "config": asdict(self.config),
                "sense_ports": [asdict(item) for item in self.config.sense_ports],
                "sense_port_defaults": asdict(SensePortProfile(1)),
                "sensor_catalog": self._sensor_catalog(),
                "steppers": [asdict(item) for item in self.config.steppers],
                "equipment": {key: asdict(value) for key, value in self.state.equipment.items()},
                "readings": {key: asdict(value) for key, value in self.state.readings.items()},
                "sensor_health": {key: asdict(value) for key, value in self.state.sensor_health.items()},
                "sensor_workers": {key: asdict(value) for key, value in self._sensor_worker_snapshots().items()},
                "water_levels": {key: value.value for key, value in self.state.water_levels.items()},
                "alarms": {key: asdict(value) for key, value in self.state.alarms.items()},
                "ato": {key: asdict(value) for key, value in self.state.ato.items()},
                "ato_runtime": ato,
                "manual_priming": dict(self.state.manual_priming),
                "stepper_active": self.state.stepper_active,
                "calibrations": calibrations,
                "dosing": dosing,
                "diagnostics": self._diagnostics(),
                "heartbeat": {"ok": True, "ts": time.time()},
                "buzzer_muted_until": self.state.buzzer_muted_until,
                "buzzer_muted_remaining_seconds": max(0.0, self.state.buzzer_muted_until - time.time()),
                "active_audible_alarm_ids": sorted(self._active_audible_alarm_ids()),
                "time": time.time(),
                "simulation": self.simulation,
            }
        snapshot["events"] = self.store.recent_events(30)
        snapshot["notifications"] = self.store.recent_alarm_events()
        return snapshot

    def performance_snapshot(self, *, stacks: bool = False) -> dict[str, Any]:
        snapshot = self.performance.snapshot(stacks=stacks)
        owners = [("buzzer pigpio notifications", self.buzzer.pi),
                  ("stepper pigpio notifications", self.stepper_engine.pi)]
        owners.extend((f"HYDROS {key} pigpio notifications", reader.pi) for key, reader in list(self._hydros_readers.items()))
        roles = {}
        for role, pi in owners:
            native_id = getattr(getattr(pi, "_notify", None), "native_id", None)
            if native_id:
                roles.setdefault(native_id, []).append(role)
        for row in snapshot["threads"]:
            row["roles"] = roles.get(row["native_id"], [])
        return snapshot

    def history(self, streams: list[str], start_ts: float, end_ts: float | None = None) -> dict[str, Any]:
        return self.store.history(streams, start_ts=start_ts, end_ts=end_ts, max_points=self.config.plot_max_points)

    def history_streams(self) -> list[dict[str, Any]]:
        catalog = self.store.stream_catalog()
        config = self.config
        names = {}
        for kind, sensors in (("temperature", materialized_temperature_sensors(config)),
                              ("water", materialized_water_level_sensors(config)), ("ph", config.ph_sensors),
                              ("analog", materialized_analog_sensors(config))):
            for sensor in sensors:
                port = getattr(sensor, "sense_port", None)
                label = sensor.name or sensor.id
                if port and label != f"Sense Port {port}":
                    label += f" · Port {port}"
                names[f"{kind}.{sensor.id}"] = label
                names[f"snapshot.{sensor.id}"] = label
        names.update({f"equipment.{p.id}": p.name or p.id for p in config.equipment})
        groups = {"temperature": "Temperature", "water": "Water level", "ph": "pH", "analog": "Analog",
                  "equipment": "Equipment", "snapshot": "Periodic snapshots", "health": "Controller health"}
        for item in catalog:
            stream = item["stream"]
            kind, _, key = stream.partition(".")
            item["group"] = groups.get(kind, "Other history")
            item["label"] = names.get(stream, (key or stream).replace("_", " "))
            item["archived"] = kind in {"temperature", "water", "ph", "analog", "equipment"} and stream not in names
        return catalog

    def update_config(self, payload: dict[str, Any]) -> AppConfig:
        with self._config_write_lock:
            return self._update_config(payload)

    def _update_config(self, payload: dict[str, Any]) -> AppConfig:
        # Implements SRS 5.4.1 Dynamic Application by replacing the active config
        # after validation and rebuilding per-config helper state.
        raw_payload = copy.deepcopy(payload)
        _migrate_raw_config(raw_payload)
        candidate = from_dict(AppConfig, raw_payload)
        apply_config_migrations(candidate)
        validate_config(candidate)
        previous = self.config
        old_profiles = sensor_runtime_profiles(previous)
        new_profiles = sensor_runtime_profiles(candidate)
        changed_ids = {key for key in old_profiles.keys() | new_profiles.keys()
                       if old_profiles.get(key) != new_profiles.get(key)}
        old_inputs, new_inputs = self._ato_input_ids(previous), self._ato_input_ids(candidate)
        changed_ids.update(old_inputs ^ new_inputs)
        # Names are display metadata and must not interrupt a running refill.
        equipment_changed = [replace(item, name="") for item in previous.equipment] != [
            replace(item, name="") for item in candidate.equipment
        ]
        ato_changed = bool(changed_ids & (old_inputs | new_inputs)) or equipment_changed or any(
            getattr(previous, key) != getattr(candidate, key) for key in ("ato", "steppers")
        )
        with self._prime_lock:
            removed = {item.id for item in previous.dosing} - {item.id for item in candidate.dosing}
            if any(self.state.dosing_faults.get(key) for key in removed):
                raise RuntimeError("Reset the dosing fault before removing its schedule.")
            removed_ato = {p.id for p in previous.ato} - {p.id for p in candidate.ato}
            if any((self.state.ato.get(key) and (self.state.ato[key].faulted or self.state.ato[key].running)) or key in self.ato.jobs for key in removed_ato):
                raise RuntimeError("Reset the ATO fault before removing its profile.")
            for old in previous.ato:
                new = next((p for p in candidate.ato if p.id == old.id), None)
                state = self.state.ato.get(old.id)
                if ((state and (state.faulted or state.running)) or old.id in self.ato.jobs) and new and any(getattr(old, key) != getattr(new, key) for key in (
                    "primary_level_sensor", "backup_failsafe_sensor", "assigned_actuator", "actuator_device_type",
                )):
                    raise RuntimeError("Reset the ATO fault before changing its sensor or actuator assignments.")
            moving = self.dosing.active or any(thread.is_alive() for thread in self._prime_threads.values())
            if moving and (previous.steppers != candidate.steppers or previous.dosing != candidate.dosing):
                raise RuntimeError("Stop the active pump before changing pump settings or dosing schedules.")
        restart_workers = self._sensor_workers_started
        runtime_touched = False
        try:
            if ato_changed:
                self.ato.quiesce("Configuration changed during refill; reset required.")
                for profile in candidate.ato:
                    if profile.actuator_device_type != "stepper":
                        equipment = next(p for p in candidate.equipment if p.id == profile.assigned_actuator)
                        self._write_equipment_output(equipment.id, False, source="ato_configuration", _profile=equipment)
            if changed_ids:
                # An overlay stack change can invalidate other temperature buses too.
                stack_changed = self._desired_kernel_one_wire_pins(previous) != self._desired_kernel_one_wire_pins(candidate)
                disabled = []
                for config in (previous, candidate):
                    for sensor in materialized_temperature_sensors(config):
                        if sensor.assigned_equipment and (sensor.id in changed_ids or (stack_changed and sensor.sense_port is not None)):
                            equipment = next(p for p in config.equipment if p.id == sensor.assigned_equipment)
                            if equipment not in disabled:
                                self._write_equipment_output(equipment.id, False, source="sensor_configuration", _profile=equipment)
                                disabled.append(equipment)
                if disabled:
                    # Once the port is empty, startup treats its former heater as
                    # ordinary equipment. Persist OFF before committing that change.
                    self._save_state()
                runtime_touched = True
                self.config = candidate
                self._rebuild_sensor_runtime(previous_config=previous, changed_ids=changed_ids)
            save_config(self.config_path, candidate)
            self.config = candidate
        except Exception:
            self.config = previous
            if runtime_touched:
                self._restore_previous_sensor_runtime_after_failed_update(restart_workers)
            raise
        finally:
            self.ato.config_changed()
        self.dosing.config_changed(previous)
        self.store.log_event("config", "Configuration reloaded from UI.")
        return self.config

    def set_sense_port(self, number: int, payload: dict[str, Any]) -> None:
        with self._config_write_lock:
            self._set_sense_port(number, payload)

    def _set_sense_port(self, number: int, payload: dict[str, Any]) -> None:
        candidate = copy.deepcopy(self.config)
        port = next(item for item in candidate.sense_ports if item.number == number)
        if "device" in payload and SensePortDevice(payload["device"]) != port.device:
            port = SensePortProfile(number, device=SensePortDevice(payload["device"]))
            if port.device == SensePortDevice.BINARY:
                port.desired_state = LevelState.SUBMERGED
            candidate.sense_ports = [port if item.number == number else item for item in candidate.sense_ports]
        field_names = {field.name for field in fields(port)}
        for key, value in payload.items():
            if key == "number" or key not in field_names:
                continue
            if key == "device":
                value = SensePortDevice(value)
            setattr(port, key, value)
        apply_config_migrations(candidate)
        validate_config(candidate)
        self._update_config(asdict(candidate))
        self.store.log_event("config", f"Sense Port {number} set to {port.device.value}.")

    def set_equipment(self, equipment_id: str, on: bool, *, source: str = "manual") -> None:
        with self._config_write_lock:
            self._set_equipment_checked(equipment_id, on, source=source)

    def _set_equipment_checked(self, equipment_id: str, on: bool, *, source: str) -> None:
        if on and self._stop.is_set():
            raise RuntimeError("Loggerhead is stopping; equipment commands are blocked.")
        for ato in self.config.ato:
            if ato.actuator_device_type != "stepper" and ato.assigned_actuator == equipment_id and source != f"ato:{ato.id}" and source not in {"startup_sensor_lockout", "restore"}:
                faulted = self.state.ato.get(ato.id) and self.state.ato[ato.id].faulted
                if ato.enabled or faulted:
                    if on:
                        raise RuntimeError("This relay is reserved by ATO; disable and reset ATO before manual control.")
                    self.ato._latch(ato.id, "Refill relay manually stopped; reset required.")
                    job = self.ato.jobs.get(ato.id)
                    if job:
                        self.ato.cancel(job, "Refill relay manually stopped; reset required.", True)
        self._set_equipment_output(equipment_id, on, source=source)

    def _set_equipment_output(self, equipment_id: str, on: bool, *, source: str) -> None:
        self._write_equipment_output(equipment_id, on, source=source)
        profile = self._equipment_profile(equipment_id)
        self.store.log_event("equipment", f"{profile.name} turned {'ON' if on else 'OFF'} by {source}.", {"id": equipment_id})
        self.mqtt.publish(f"equipment/{equipment_id}", {"on": on, "source": source})
        self._save_state()

    def _write_equipment_output(self, equipment_id: str, on: bool, *, source: str, _profile: EquipmentProfile | None = None) -> None:
        """Hardware and state only: safety shutdown must not wait on logging."""
        profile = _profile or self._equipment_profile(equipment_id)
        with self._equipment_io_lock:
            io_lock = self._equipment_io_locks.setdefault((profile.driver, profile.kasa_host, profile.pin_or_outlet), threading.RLock())
        with io_lock:
            if profile.driver == EquipmentDriver.MCP23017_RELAY:
                relay = RELAYS[profile.pin_or_outlet]
                active = MCP23017RelayBoard.software_to_physical(on, normally_on=profile.normally_on, relay=relay)
                self.relay_board.set_pin(relay.mcp_pin, active)
            elif profile.driver == EquipmentDriver.KASA_HS300:
                KasaHS300Client(profile.kasa_host).set_outlet(int(profile.pin_or_outlet), on)
            with self._state_lock:
                self.state.equipment[equipment_id] = EquipmentState(equipment_id, on, source)
    def reset_ato(self, ato_id: str) -> None:
        self.ato.reset(ato_id)

    def _claim_motion(self, owner: str, pump_id: str) -> None:
        # Callers hold _prime_lock from reservation through start publication.
        if self._motion_owner:
            raise RuntimeError(f"Motor subsystem is already active: {self._motion_owner[0]}.")
        if self._stop.is_set() or self.stepper_engine._fault:
            raise RuntimeError("Motor subsystem is stopping or has a latched safety fault.")
        if hasattr(self, "ato") and self._stepper_profile(pump_id).assignment in self.ato.blocked_pumps:
            raise RuntimeError("Reset the persisted ATO safety fault before using this pump.")
        for profile in self.config.ato:
            state = self.state.ato.get(profile.id)
            if profile.assigned_actuator == pump_id and state and state.faulted:
                raise RuntimeError("Reset the ATO safety fault before using this pump.")
        self._motion_owner = owner, pump_id
        with self._state_lock:
            self.state.stepper_active = pump_id

    def _release_motion(self, owner: str) -> None:
        if self._motion_owner and self._motion_owner[0] == owner:
            self._motion_owner = None
            with self._state_lock:
                self.state.stepper_active = None

    def silence_buzzer(self) -> dict[str, Any]:
        muted_until = time.time() + self.config.buzzer.rearm_seconds
        with self._state_lock:
            self.state.buzzer_muted_until = muted_until
        self.buzzer.stop()
        self.store.log_event("alarm", "Buzzer temporarily silenced.")
        self._save_state()
        return {"muted_until": muted_until, "rearm_seconds": self.config.buzzer.rearm_seconds}

    def set_alarm_enabled(self, enabled: bool) -> None:
        self.config.buzzer.alarm_enabled = enabled
        save_config(self.config_path, self.config)
        if not enabled:
            self.buzzer.stop()
        self.store.log_event("alarm", f"Global alarm {'enabled' if enabled else 'disabled'}.")
        self._save_state()

    @measured("prime.command")
    def set_manual_priming(
        self,
        stepper_id: str,
        enabled: bool,
        *,
        speed_steps_per_second: int | None = None,
        max_seconds: float | None = None,
        max_steps: int | None = None,
        purpose: str = "manual",
    ) -> dict[str, Any]:
        with self._config_write_lock if enabled else nullcontext():
            return self._set_manual_priming(stepper_id, enabled, speed_steps_per_second=speed_steps_per_second,
                                           max_seconds=max_seconds, max_steps=max_steps, purpose=purpose)

    def _set_manual_priming(
        self, stepper_id: str, enabled: bool, *, speed_steps_per_second: int | None = None,
        max_seconds: float | None = None, max_steps: int | None = None, purpose: str = "manual",
    ) -> dict[str, Any]:
        if not enabled:
            return self._stop_manual_priming(stepper_id)
        with self._prime_lock:
            profile = self._stepper_profile(stepper_id)
            if enabled and self._stop.is_set():
                raise RuntimeError("Loggerhead is stopping; manual priming cannot be started.")
            if speed_steps_per_second is not None:
                if type(speed_steps_per_second) is not int:
                    raise DiagnosticHalt("Manual priming speed override must be an integer step/s value.")
                profile = replace(profile, manual_speed_steps_per_second=speed_steps_per_second)
            speed = self._manual_prime_speed(profile)
            if max_seconds is not None:
                if (
                    isinstance(max_seconds, bool)
                    or not isinstance(max_seconds, int | float)
                    or not math.isfinite(max_seconds)
                    or not 0 < max_seconds <= profile.manual_max_seconds
                ):
                    raise DiagnosticHalt("Manual priming duration must be positive and no greater than the configured limit.")
                profile = replace(profile, manual_max_seconds=float(max_seconds))
            if max_steps is not None:
                if type(max_steps) is not int or not 1 <= max_steps <= profile.manual_max_steps:
                    raise DiagnosticHalt("Requested steps must be a positive integer within the saved priming step limit.")
                profile = replace(profile, manual_max_steps=max_steps)
            if self.dosing.active:
                raise RuntimeError("A scheduled dose is active; stop it before priming or calibrating.")
            if any(p.enabled and p.assigned_actuator == stepper_id for p in self.config.ato):
                raise RuntimeError("Disable ATO before manually priming or calibrating its refill pump.")
            for key, thread in list(self._prime_threads.items()):
                if not thread.is_alive():
                    self._clear_prime_worker_locked(key)
            active_threads = {
                key: thread for key, thread in self._prime_threads.items() if thread.is_alive()
            }
            if active_threads:
                raise RuntimeError(f"Manual priming is already active for {next(iter(active_threads))}.")
            with self._state_lock:
                manual_active = any(self.state.manual_priming.values())
            if manual_active:
                raise RuntimeError("Only one pump may be manually primed at a time.")
            self._claim_motion(f"prime:{stepper_id}", stepper_id)
            stop = threading.Event()
            thread = threading.Thread(
                target=self._prime_loop,
                args=(profile, stop, speed),
                name=f"prime-{stepper_id}",
                daemon=True,
            )
            self._prime_stop[stepper_id] = stop
            self._prime_threads[stepper_id] = thread
            operation_id = uuid.uuid4().hex
            self._prime_pending.add(stepper_id)
            self._prime_results[stepper_id] = {
                "operation_id": operation_id, "purpose": purpose, "state": "starting",
                "requested_steps": profile.manual_max_steps, "confirmed_steps": 0, "possible_steps": 0,
                "speed_steps_per_second": speed, "started_at": time.time(),
            }
            with self._state_lock:
                self.state.manual_priming[stepper_id] = True
                self.state.stepper_active = stepper_id
        # Keep the configuration/start reservation, not the pump-state lock,
        # while fsync waits on storage. Stop can cancel this pending start.
        cancelled = False
        try:
            self._save_state()
            with self._prime_lock:
                cancelled = stop.is_set() or self._stop.is_set()
                if cancelled:
                    self._release_motion(f"prime:{stepper_id}")
                    self._prime_results[stepper_id].update(state="cancelled", reason="cancelled_before_start", finished_at=time.time())
                    with self._state_lock:
                        self.state.manual_priming[stepper_id] = False
                        if self.state.stepper_active == stepper_id:
                            self.state.stepper_active = None
                else:
                    self._prime_results[stepper_id]["state"] = "running"
                    thread.start()
        except Exception as exc:
            with self._prime_lock:
                self._release_motion(f"prime:{stepper_id}")
                self._prime_results[stepper_id].update(state="failed", error=str(exc), finished_at=time.time())
                with self._state_lock:
                    self.state.manual_priming[stepper_id] = False
                    if self.state.stepper_active == stepper_id:
                        self.state.stepper_active = None
            raise
        finally:
            with self._prime_lock:
                self._prime_pending.discard(stepper_id)
                self._clear_prime_worker_locked(stepper_id)
        if cancelled:
            self._save_state()
        self.store.log_event("dosing", f"{profile.name} manual priming {'cancelled before motion' if cancelled else f'started at {speed} step/s'}.")
        return {"id": stepper_id, "priming": not cancelled, "state": "cancelled" if cancelled else "started",
                "speed_steps_per_second": speed, "operation_id": operation_id}

    def _stop_manual_priming(self, stepper_id: str) -> dict[str, Any]:
        with self._prime_lock:
            ato_job = next((job for job in self.ato.jobs.values() if job.pump and job.pump.id == stepper_id), None)
            if ato_job:
                self.ato.cancel(ato_job, "Refill manually stopped; reset required.", True)
                return {"id": stepper_id, "priming": False, "state": "stopping"}
            profile = self._stepper_profile(stepper_id)
            schedule = self.dosing.active
            if schedule and schedule["pump_id"] == stepper_id:
                schedule_id = schedule["schedule_id"]
            else:
                schedule_id = None
                stop = self._prime_stop.get(stepper_id)
                thread = self._prime_threads.get(stepper_id)
                pending = stepper_id in self._prime_pending
                if stop:
                    stop.set()
                if not thread or not thread.is_alive():
                    self._clear_prime_worker_locked(stepper_id)
                with self._state_lock:
                    self.state.manual_priming[stepper_id] = False
                    if self.state.stepper_active == stepper_id:
                        self.state.stepper_active = None
        if schedule_id:
            self.dosing.pause(schedule_id, True)
            return {"id": stepper_id, "priming": False, "state": "stopping"}
        if stop:
            self.stepper_engine.request_stop()
        self.store.log_event("dosing", f"{profile.name} manual priming stop requested.")
        self._save_state()
        return {"id": stepper_id, "priming": False, "state": "stopping" if pending or (thread and thread.is_alive()) else "stopped"}

    def start_calibration(self, stepper_id: str, steps: int, speed_steps_per_second: int | None = None) -> dict[str, Any]:
        profile = self._stepper_profile(stepper_id)
        if type(steps) is not int or not 1 <= steps <= profile.manual_max_steps:
            raise DiagnosticHalt("Calibration steps must be a positive integer within the pump's step limit.")
        speed = self._manual_prime_speed(profile) if speed_steps_per_second is None else speed_steps_per_second
        if type(speed) is not int or not 1 <= speed <= MAX_MANUAL_PRIME_STEPS_PER_SECOND:
            raise DiagnosticHalt("Calibration speed must be an integer from 1 to 5000 step/s.")
        if steps / speed + 2 > profile.manual_max_seconds:
            raise DiagnosticHalt("Calibration cannot complete within the pump's priming time limit.")
        return self.set_manual_priming(stepper_id, True, speed_steps_per_second=speed,
                                      max_steps=steps, purpose="calibration")

    def preview_dosing(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw = copy.deepcopy(payload)
        _migrate_raw_config(raw)
        candidate = from_dict(AppConfig, raw)
        apply_config_migrations(candidate)
        validate_config(candidate)
        return self.dosing.preview(candidate)

    @measured("prime.worker")
    def _prime_loop(self, profile: StepperProfile, stop: threading.Event, speed_steps_per_second: int) -> None:
        assignment = require_stepper(profile.assignment)
        try:
            result = self.stepper_engine.run_continuous(
                assignment,
                stop_event=stop,
                steps_per_second=speed_steps_per_second,
                run_current_ma=profile.run_current_ma,
                hold_current_ma=profile.hold_current_ma,
                microsteps=profile.microsteps,
                stallguard_threshold=profile.stallguard_threshold,
                direction_high=profile.direction_high,
                max_seconds=profile.manual_max_seconds,
                max_steps=profile.manual_max_steps,
            )
            with self._prime_lock:
                record = self._prime_results.get(profile.id)
                calibration_completed = False
                if record:
                    record.update({"state": "completed" if result.reason == "max_steps" and result.steps_sent == profile.manual_max_steps and not result.interrupted_batch else "incomplete",
                                   "confirmed_steps": result.steps_sent, "possible_steps": result.possible_steps,
                                   "reason": result.reason, "finished_at": time.time()})
                    calibration_completed = record["purpose"] == "calibration" and record["state"] == "completed"
            if result.reason in self.MANUAL_PRIME_LIMIT_REASONS and not calibration_completed:
                self._handle_manual_prime_limit(profile, result)
        except Exception as exc:
            with self._prime_lock:
                record = self._prime_results.get(profile.id)
                if record:
                    record.update({"state": "failed", "error": str(exc), "finished_at": time.time()})
            LOGGER.exception("%s manual priming fault.", profile.name)
            self._activate_alarm(f"stepper:{profile.id}", f"{profile.name} manual priming fault: {exc}", priority="high")
        finally:
            try:
                self.stepper_engine.stop(assignment)
            except Exception as exc:
                LOGGER.critical("%s manual priming cleanup could not verify driver disabled: %s", profile.name, exc)
                with self._prime_lock:
                    record = self._prime_results.get(profile.id)
                    if record:
                        record.update({"state": "failed", "error": str(exc), "finished_at": time.time()})
                try:
                    self._activate_alarm(f"stepper:{profile.id}:cleanup", f"{profile.name} cleanup fault: {exc}", priority="critical")
                except Exception:
                    LOGGER.exception("Could not report critical cleanup fault for %s.", profile.name)
            with self._prime_lock:
                self._release_motion(f"prime:{profile.id}")
                self._clear_prime_worker_locked(profile.id)
                with self._state_lock:
                    self.state.manual_priming[profile.id] = False
                    if self.state.stepper_active == profile.id:
                        self.state.stepper_active = None
            self._save_state()

    def handle_mqtt_command(self, topic: str, payload: Any) -> None:
        # Implements SRS 4.8.2 Command Subscription.
        if topic.startswith("equipment/"):
            equipment_id = topic.split("/", 1)[1]
            on = bool(payload.get("on") if isinstance(payload, dict) else payload)
            self.set_equipment(equipment_id, on, source="mqtt")

    def _restore_equipment_defaults(self) -> None:
        startup_locked = self._temperature_controlled_equipment_ids()
        startup_locked.update(p.assigned_actuator for p in self.config.ato if p.actuator_device_type != "stepper")
        for item in self.config.equipment:
            if item.id in startup_locked:
                self.set_equipment(item.id, False, source="startup_sensor_lockout")
            else:
                existing = self.state.equipment.get(item.id)
                desired = existing.on if existing else item.default_on
                self.set_equipment(item.id, desired, source="restore")

    def _temperature_controlled_equipment_ids(self) -> set[str]:
        return {sensor.assigned_equipment for sensor in materialized_temperature_sensors(self.config) if sensor.assigned_equipment}

    def _invalidate_configured_sensor_readings_on_startup(self) -> None:
        now = time.time()
        configured_ids = {sensor["id"] for sensor in self._configured_sensor_catalog()}
        with self._state_lock:
            for sensor_id in configured_ids:
                reading = self.state.readings.get(sensor_id)
                if reading:
                    reading.ok = False
                health = self.state.sensor_health.setdefault(sensor_id, SensorHealth(sensor_id))
                health.status = "initializing"
                health.worker_state = "starting"
                health.data_status = "initializing"
                health.last_error = "Waiting for fresh sensor validation after startup."
                health.last_attempt_ts = now

    def _clear_transient_stepper_state(self) -> None:
        with self._state_lock:
            self.state.stepper_active = None
            self.state.manual_priming = {item.id: False for item in self.config.steppers}

    def _restore_previous_sensor_runtime_after_failed_update(self, restart_workers: bool) -> None:
        try:
            self._rebuild_sensor_runtime()
            self._invalidate_configured_sensor_readings_on_startup()
            if restart_workers and not self._sensor_workers_started:
                self._start_sensor_workers()
        except Exception as exc:
            message = f"Could not restore previous sensor runtime after failed config update: {exc}"
            LOGGER.critical(message)
            self._activate_alarm("sensor:runtime-restore", message, priority="critical")

    def _rebuild_sensor_runtime(self, *, previous_config: AppConfig | None = None, changed_ids: set[str] | None = None) -> None:
        restart_workers = self._sensor_workers_started
        previous_config = previous_config or self.config
        previous_kernel_pins = set(self._kernel_one_wire_pins)
        desired_kernel_pins = self._desired_kernel_one_wire_pins(self.config)
        reconcile_kernel = changed_ids is None or previous_kernel_pins != desired_kernel_pins
        if reconcile_kernel:
            try:
                previous_kernel_pins.update(self.temperature_reader.owned_runtime_one_wire_pins())
            except Exception as exc:
                LOGGER.warning("Could not query Loggerhead-owned runtime 1-Wire overlays: %s", exc)
        if changed_ids is not None and reconcile_kernel:
            changed_ids = changed_ids.copy()
            for config in (previous_config, self.config):
                changed_ids.update(self._sensor_ids_for_bcm_pins(previous_kernel_pins | desired_kernel_pins, config=config))
        affected_transition_pins = previous_kernel_pins ^ desired_kernel_pins
        self._mark_sensor_transition_pins(
            (affected_transition_pins | previous_kernel_pins) if reconcile_kernel else set(),
            "SensePort backend transition in progress.",
            configs=(previous_config, self.config),
        )
        stuck_workers = self._stop_sensor_workers() if changed_ids is None else self._stop_sensor_workers(changed_ids)
        if stuck_workers:
            message = f"Cannot replace sensor configuration; workers did not stop: {', '.join(stuck_workers)}."
            LOGGER.critical(message)
            self._activate_alarm("sensor:worker-stop", message, priority="high")
            raise HardwareFault(message)
        self._close_sensor_readers(changed_ids)
        release_errors: list[str] = []
        for bcm_pin in sorted(previous_kernel_pins - desired_kernel_pins):
            self._mark_sensor_transition_pins(
                previous_kernel_pins,
                f"Preparing runtime 1-Wire overlay release on BCM {bcm_pin}; readings paused for revalidation.",
                configs=(previous_config, self.config),
            )
            try:
                result = self.temperature_reader.release_kernel_one_wire(bcm_pin)
                if result.affected_gpios:
                    LOGGER.warning(
                        "Releasing runtime w1-gpio overlay on BCM %s affected later runtime overlays on BCM pins %s.",
                        bcm_pin,
                        result.affected_gpios,
                    )
                    self._mark_sensor_transition_pins(
                        set(result.affected_gpios),
                        "Runtime overlay stack was disturbed during another SensePort transition; waiting for revalidation.",
                        configs=(previous_config, self.config),
                    )
                self._resolve_alarm(f"sensor:gpio:{bcm_pin}:release", f"GPIO {bcm_pin} overlay release succeeded.")
                if result.safe_input is True:
                    self._resolve_alarm(f"sensor:gpio:{bcm_pin}:handoff", f"GPIO {bcm_pin} input handoff verified.")
                else:
                    message = f"Kernel 1-Wire GPIO input handoff could not be verified on BCM {bcm_pin}. Check boot overlays and GPIO ownership."
                    LOGGER.critical(message)
                    self._activate_alarm(f"sensor:gpio:{bcm_pin}:handoff", message, priority="high")
                    release_errors.append(message)
            except Exception as exc:
                message = f"Could not release kernel 1-Wire backend on BCM {bcm_pin}: {exc}"
                LOGGER.exception(message)
                self._activate_alarm(f"sensor:gpio:{bcm_pin}:release", message, priority="high")
                release_errors.append(message)
        if release_errors:
            raise HardwareFault("; ".join(release_errors))
        self._hydros = {key: value for key, value in self._hydros.items() if changed_ids is not None and key not in changed_ids}
        for sensor in materialized_water_level_sensors(self.config):
            if changed_ids is not None and sensor.id not in changed_ids:
                continue
            if sensor.driver == WaterLevelDriver.BINARY:
                port = SENSE_PORTS[sensor.sense_port]
                self._binary_readers[sensor.id] = BinaryLevelSensor(
                    port.digital_bcm, invert=sensor.invert_binary, simulation=self.simulation
                )
            if sensor.driver != WaterLevelDriver.HYDROS_TRIPLE:
                continue
            classifier = HydrosTripleClassifier(
                debounce_samples=sensor.debounce_samples,
                activity_timeout=sensor.activity_timeout,
            )
            self._hydros[sensor.id] = classifier
            port = SENSE_PORTS[sensor.sense_port]
            try:
                self._hydros_readers[sensor.id] = HydrosPulseReader(
                    port.digital_bcm,
                    classifier,
                    simulation=self.simulation,
                )
            except Exception as exc:
                LOGGER.warning("HYDROS reader unavailable for %s on BCM %s: %s", sensor.id, port.digital_bcm, exc)
        for bcm_pin in sorted(desired_kernel_pins if reconcile_kernel else ()):
            try:
                self.temperature_reader.configure_kernel_one_wire(bcm_pin)
            except Exception as exc:
                message = f"Kernel 1-Wire backend is not ready on BCM {bcm_pin}: {exc}"
                LOGGER.warning(message)
                self._mark_sensor_transition_pins({bcm_pin}, message, configs=(self.config,))
        if reconcile_kernel:
            self.temperature_reader.complete_kernel_one_wire_configuration()
        configured_ids = {sensor["id"] for sensor in self._configured_sensor_catalog()}
        self._sensor_next_due = {key: value for key, value in self._sensor_next_due.items() if key in configured_ids}
        self._sensor_last_applied_attempt = {
            key: value for key, value in self._sensor_last_applied_attempt.items() if key in configured_ids
        }
        with self._state_lock:
            for key in changed_ids or ():
                self.state.readings.pop(key, None)
                self.state.water_levels.pop(key, None)
                self.state.sensor_health.pop(key, None)
                self._level_since.pop(key, None)
                self._sensor_last_applied_attempt.pop(key, None)
                self._sensor_next_due.pop(key, None)
            if changed_ids:
                old = sensor_runtime_profiles(previous_config)
                new = sensor_runtime_profiles(self.config)
                for key in changed_ids:
                    if key in old and (key not in new or
                                       getattr(old[key], "driver", None) != getattr(new[key], "driver", None)):
                        for prefix in ("sensor", "water", "temperature", "analog", "ph"):
                            alarm_id = f"{prefix}:{key}"
                            if alarm_id in self.state.alarms:
                                self.state.alarms[alarm_id].active = False
                            self.notifications.last_sent.pop(alarm_id, None)
                            self._restart_suppressed_alarm_ids.discard(alarm_id)
            self.state.sensor_health = {
                key: value for key, value in self.state.sensor_health.items() if key in configured_ids
            }
        self._kernel_one_wire_pins = desired_kernel_pins
        self._install_sensor_workers(self._build_sensor_worker_specs(), changed_ids)
        if restart_workers:
            self._start_sensor_workers()
        self._reconcile_sensor_alarms()

    def _reconcile_sensor_alarms(self) -> None:
        catalog = self._configured_sensor_catalog()
        configured = {item["id"] for item in catalog}
        valid_alarms = {f"sensor:{item['id']}" for item in catalog}
        valid_alarms.update(f"{item['kind']}:{item['id']}" for item in catalog)
        retired: list[str] = []
        with self._state_lock:
            for alarm_id, alarm in self.state.alarms.items():
                sensor_alarm = alarm_id.startswith(("temperature:", "water:", "analog:", "ph:"))
                resolved_lifecycle = alarm_id in {"sensor:worker-stop", "sensor:runtime-restore"}
                # GPIO safety faults use additional colon-separated components.
                sensor_alarm |= alarm_id.startswith("sensor:") and alarm_id.count(":") == 1 and not resolved_lifecycle
                if alarm.active and ((sensor_alarm and alarm_id not in valid_alarms) or resolved_lifecycle):
                    alarm.active = False
                    retired.append(alarm_id)
            self.state.readings = {
                key: value for key, value in self.state.readings.items()
                if key in configured or key.startswith("health_")
            }
            self.state.water_levels = {
                key: value for key, value in self.state.water_levels.items() if f"water:{key}" in valid_alarms
            }
            self._level_since = {key: value for key, value in self._level_since.items() if key in configured}
        if retired:
            self.store.log_event("alarm", "Resolved alarms after sensor runtime reconciliation.", {"alarm_ids": retired})

    def _desired_kernel_one_wire_pins(self, config: AppConfig) -> set[int]:
        pins: set[int] = set()
        for sensor in materialized_temperature_sensors(config):
            if sensor.driver == TemperatureDriver.ONE_WIRE_BUS and sensor.sense_port is not None:
                pins.add(SENSE_PORTS[sensor.sense_port].digital_bcm)
        return pins

    def _sensor_ids_for_bcm_pins(self, pins: set[int], *, config: AppConfig | None = None) -> set[str]:
        config = config or self.config
        ids: set[str] = set()
        if not pins:
            return ids
        for sensor in materialized_temperature_sensors(config):
            if sensor.sense_port is None:
                continue
            if SENSE_PORTS[sensor.sense_port].digital_bcm in pins:
                ids.add(sensor.id)
        for sensor in materialized_water_level_sensors(config):
            if SENSE_PORTS[sensor.sense_port].digital_bcm in pins:
                ids.add(sensor.id)
        for sensor in materialized_analog_sensors(config):
            if SENSE_PORTS[sensor.sense_port].digital_bcm in pins:
                ids.add(sensor.id)
        return ids

    def _mark_sensor_transition_pins(self, pins: set[int], message: str, *, configs: tuple[AppConfig, ...] | None = None) -> None:
        ids: set[str] = set()
        for config in configs or (self.config,):
            ids.update(self._sensor_ids_for_bcm_pins(pins, config=config))
        if not ids:
            return
        now = time.time()
        with self._state_lock:
            for sensor_id in ids:
                health = self.state.sensor_health.setdefault(sensor_id, SensorHealth(sensor_id))
                health.status = "stale"
                health.worker_state = "stopped"
                health.data_status = "stale"
                health.last_error = message
                reading = self.state.readings.get(sensor_id)
                if reading:
                    reading.ok = False
                health.last_attempt_ts = now

    def _close_sensor_readers(self, sensor_ids: set[str] | None = None) -> None:
        failed = []
        for readers in (self._binary_readers, self._hydros_readers):
            for sensor_id, reader in list(readers.items()):
                if sensor_ids is not None and sensor_id not in sensor_ids:
                    continue
                try:
                    reader.close()
                    del readers[sensor_id]
                except Exception as exc:
                    LOGGER.warning("Sensor resource cleanup failed for %s: %s", sensor_id, exc)
                    failed.append(sensor_id)
        if failed:
            raise HardwareFault(f"Sensor resources did not close; GPIO handoff blocked: {', '.join(failed)}.")

    def _build_sensor_worker_specs(self) -> list[SensorWorkerSpec]:
        specs: list[SensorWorkerSpec] = []
        ato_inputs = self._ato_input_ids(self.config)
        ato_inputs.update(sensor_id for profile in self.config.ato
                          if self.state.ato.get(profile.id) and (self.state.ato[profile.id].faulted or self.state.ato[profile.id].running)
                          for sensor_id in (profile.primary_level_sensor, profile.backup_failsafe_sensor))
        for sensor in materialized_temperature_sensors(self.config):
            stale_after = self._stale_after(sensor.check_frequency)

            def read_temperature(stop: threading.Event, sensor=sensor, stale_after=stale_after) -> SensorReadResult:
                del stale_after
                value, metadata = self._read_temperature_with_metadata_threadsafe(sensor, stop_event=stop)
                if metadata.get("crc_valid") is True:
                    bcm_pin = metadata["bcm_pin"]
                    with self._state_lock:
                        alarm = self.state.alarms.get(f"sensor:gpio:{bcm_pin}:release")
                        check_ownership = alarm is not None and alarm.active
                    if check_ownership:
                        metadata["overlay_ownership_verified"] = self.temperature_reader.verifies_runtime_overlay_ownership(
                            bcm_pin, metadata["bus_master"]
                        )
                return SensorReadResult(sensor.id, "temperature", round(value, 3), "F", metadata=metadata)

            specs.append(
                SensorWorkerSpec(
                    sensor.id,
                    "temperature",
                    sensor.check_frequency,
                    stale_after,
                    read_temperature,
                    read_timeout_seconds=stale_after,
                )
            )
        for sensor in self.config.ph_sensors:
            stale_after = self._stale_after(sensor.check_frequency)

            def read_ph(stop: threading.Event, sensor=sensor) -> SensorReadResult:
                if self.simulation:
                    value = self.ph_sensor.read_ph()
                else:
                    with self._i2c_lock:
                        self.ph_sensor.request_read()
                    if stop.wait(0.9):
                        raise RuntimeError("pH read cancelled.")
                    with self._i2c_lock:
                        value = self.ph_sensor.read_response()
                return SensorReadResult(sensor.id, "ph", round(value, 3), "pH")

            specs.append(
                SensorWorkerSpec(sensor.id, "ph", sensor.check_frequency, stale_after, read_ph, read_timeout_seconds=stale_after)
            )
        for sensor in materialized_analog_sensors(self.config):
            stale_after = self._stale_after(sensor.check_frequency)

            def read_analog(_stop: threading.Event, sensor=sensor) -> SensorReadResult:
                port = SENSE_PORTS[sensor.sense_port]
                with self._i2c_lock:
                    raw = self.analog_reader.read_voltage(port.ads1115_address, port.analog_channel)
                value = raw * sensor.scale + sensor.offset
                return SensorReadResult(
                    sensor.id,
                    "analog",
                    round(value, 3),
                    sensor.unit,
                    metadata={"raw_voltage": raw, "ads1115_address": port.ads1115_address, "analog_channel": port.analog_channel},
                )

            specs.append(
                SensorWorkerSpec(
                    sensor.id,
                    "analog",
                    sensor.check_frequency,
                    stale_after,
                    read_analog,
                    read_timeout_seconds=stale_after,
                )
            )
        for sensor in materialized_water_level_sensors(self.config):
            stale_after = self._stale_after(sensor.check_frequency, sensor.activity_timeout)
            ato_input = sensor.id in ato_inputs
            interval = min(sensor.check_frequency, self.ATO_LEVEL_MAX_POLL_SECONDS) if ato_input else sensor.check_frequency
            if ato_input:
                stale_after = min(stale_after, 2.0)
            if sensor.driver == WaterLevelDriver.BINARY:

                def read_binary(_stop: threading.Event, sensor=sensor) -> SensorReadResult:
                    port = SENSE_PORTS[sensor.sense_port]
                    with self._gpio_lock:
                        level = self._binary_readers[sensor.id].read_state()
                    return SensorReadResult(
                        sensor.id,
                        "water",
                        level.value,
                        metadata={"driver": sensor.driver.value, "bcm_pin": port.digital_bcm},
                    )

                specs.append(
                    SensorWorkerSpec(
                        sensor.id,
                        "water",
                        interval,
                        stale_after,
                        read_binary,
                        read_timeout_seconds=stale_after,
                    )
                )
                continue

            if sensor.driver == WaterLevelDriver.HYDROS_SKIMMER:
                def read_skimmer(stop: threading.Event, sensor=sensor) -> SensorReadResult:
                    return self._read_skimmer(sensor, stop)

                specs.append(SensorWorkerSpec(
                    sensor.id, "water", interval, stale_after, read_skimmer, read_timeout_seconds=stale_after
                ))
                continue

            def read_hydros(stop: threading.Event, sensor=sensor, interval=interval, ato_input=ato_input) -> SensorReadResult:
                reader = self._hydros_readers.get(sensor.id)
                if reader is None:
                    raise HardwareUnavailable(f"HYDROS PWM reader is unavailable for {sensor.id}.")
                level = reader.read_state(stop_event=stop)
                diagnostics = reader.diagnostics()
                diagnostics.update(configured_poll_seconds=sensor.check_frequency, effective_poll_seconds=interval,
                                   ato_monitoring=ato_input)
                if level == LevelState.INACTIVE:
                    return SensorReadResult(
                        sensor.id,
                        "water",
                        level.value,
                        data_status="stale",
                        error=f"HYDROS PWM acquisition inactive: {diagnostics.get('last_acquisition_reason', 'no pulses')}.",
                        metadata=diagnostics,
                    )
                if level == LevelState.UNKNOWN:
                    return SensorReadResult(
                        sensor.id,
                        "water",
                        level.value,
                        data_status="read_error",
                        error=f"HYDROS PWM acquisition invalid: {diagnostics.get('last_acquisition_reason', 'unstable frequency')}.",
                        metadata=diagnostics,
                    )
                return SensorReadResult(sensor.id, "water", level.value, metadata=diagnostics)

            specs.append(
                SensorWorkerSpec(
                    sensor.id,
                    "water",
                    interval,
                    stale_after,
                    read_hydros,
                    read_timeout_seconds=stale_after,
                )
            )
        return specs

    def _read_skimmer(self, sensor: WaterLevelSensorProfile, stop: threading.Event) -> SensorReadResult:
        port = SENSE_PORTS[sensor.sense_port]
        samples = []
        for index in range(sensor.debounce_samples):
            if stop.wait(0.03 if index else 0):
                raise HardwareUnavailable("HYDROS skimmer reading cancelled.")
            with self._i2c_lock:
                voltage = 3.019 if self.simulation else self.analog_reader.read_voltage(port.ads1115_address, port.analog_channel)
            samples.append(voltage)

        states = {HydrosSkimmerClassifier.classify(sample) for sample in samples}
        level = next(iter(states)) if len(states) == 1 else LevelState.UNKNOWN
        diagnostics = {
            "driver": sensor.driver.value,
            "raw_voltage": statistics.median(samples),
            "min_voltage": min(samples),
            "max_voltage": max(samples),
            "ads1115_address": port.ads1115_address,
            "analog_channel": port.analog_channel,
            "voltage_windows": {state.value: window for state, window in HydrosSkimmerClassifier.WINDOWS.items()},
        }
        if level == LevelState.INACTIVE:
            return SensorReadResult(sensor.id, "water", level.value, data_status="disconnected",
                                    error="HYDROS skimmer signal is missing or below its connected voltage range.",
                                    metadata=diagnostics)
        if level == LevelState.UNKNOWN:
            return SensorReadResult(sensor.id, "water", level.value, data_status="read_error",
                                    error="HYDROS skimmer voltage is unstable or outside a known state.",
                                    metadata=diagnostics)
        return SensorReadResult(sensor.id, "water", level.value, metadata=diagnostics)

    @staticmethod
    def _ato_input_ids(config: AppConfig) -> set[str]:
        return {sensor_id for profile in config.ato if profile.enabled
                for sensor_id in (profile.primary_level_sensor, profile.backup_failsafe_sensor)}

    def _install_sensor_workers(self, specs: list[SensorWorkerSpec], changed_ids: set[str] | None = None) -> None:
        with self._sensor_worker_lock:
            self._sensor_workers = {
                spec.sensor_id: self._sensor_workers[spec.sensor_id]
                if changed_ids is not None and spec.sensor_id not in changed_ids and spec.sensor_id in self._sensor_workers
                else SensorWorker(spec) for spec in specs
            }

    def _start_sensor_workers(self) -> None:
        with self._sensor_worker_lock:
            self._sensor_workers_started = True
            for worker in self._sensor_workers.values():
                worker.start()

    def _stop_sensor_workers(self, sensor_ids: set[str] | None = None) -> list[str]:
        with self._sensor_worker_lock:
            workers = [worker for key, worker in self._sensor_workers.items() if sensor_ids is None or key in sensor_ids]
            self._sensor_workers_started = False
        stuck: list[str] = []
        for worker in workers:
            if not worker.stop(timeout=self.SENSOR_WORKER_STOP_TIMEOUT_SECONDS):
                stuck.append(worker.sensor_id)
        return stuck

    def _stop_sensor_workers_checked(self) -> None:
        stuck_workers = self._stop_sensor_workers()
        if stuck_workers:
            raise HardwareFault(f"Sensor workers did not stop: {', '.join(stuck_workers)}.")

    def _sensor_worker_snapshots(self) -> dict[str, SensorWorkerSnapshot]:
        with self._sensor_worker_lock:
            return {key: worker.snapshot() for key, worker in self._sensor_workers.items()}

    def _supervise_sensor_workers(self) -> None:
        if not self._sensor_workers_started or self._stop.is_set():
            return
        with self._sensor_worker_lock:
            workers = list(self._sensor_workers.values())
        for worker in workers:
            snapshot = worker.snapshot()
            if snapshot.worker_state == "failed" and not snapshot.thread_alive:
                LOGGER.warning("Restarting failed sensor worker %s.", snapshot.sensor_id)
                worker.start()

    def _retire_manual_prime_limit_alarms(self) -> None:
        with self._state_lock:
            for alarm in self.state.alarms.values():
                if alarm.id.startswith("stepper:") and alarm.id.endswith(":prime-limit"):
                    alarm.active = False

    def _stepper_profile(self, stepper_id: str) -> StepperProfile:
        for item in self.config.steppers:
            if item.id == stepper_id:
                return item
        raise KeyError(stepper_id)

    def _manual_prime_speed(self, profile: StepperProfile) -> int:
        try:
            speed = int(profile.manual_speed_steps_per_second)
        except (TypeError, ValueError) as exc:
            raise DiagnosticHalt(f"{profile.name} has invalid manual priming speed.") from exc
        if speed < MIN_MANUAL_PRIME_STEPS_PER_SECOND or speed > MAX_MANUAL_PRIME_STEPS_PER_SECOND:
            raise DiagnosticHalt(
                f"{profile.name} manual priming speed must be between "
                f"{MIN_MANUAL_PRIME_STEPS_PER_SECOND} and {MAX_MANUAL_PRIME_STEPS_PER_SECOND} step/s."
            )
        return speed

    def _clear_prime_worker_locked(self, stepper_id: str) -> None:
        if stepper_id in self._prime_pending:
            return
        thread = self._prime_threads.get(stepper_id)
        if thread is None or not thread.is_alive() or thread is threading.current_thread():
            self._prime_stop.pop(stepper_id, None)
            self._prime_threads.pop(stepper_id, None)

    def _prime_threads_snapshot(self) -> dict[str, threading.Thread]:
        with self._prime_lock:
            return dict(self._prime_threads)

    @measured("state.persist")
    def _save_state(self) -> None:
        self.state_store.save(self.state)

    def _configured_sensor_catalog(self) -> list[dict[str, Any]]:
        catalog: list[dict[str, Any]] = []
        for item in materialized_water_level_sensors(self.config):
            catalog.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "kind": "water",
                    "check_frequency": item.check_frequency,
                    "stale_after": self._stale_after(item.check_frequency, item.activity_timeout),
                }
            )
        for item in materialized_temperature_sensors(self.config):
            catalog.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "kind": "temperature",
                    "check_frequency": item.check_frequency,
                    "stale_after": self._stale_after(item.check_frequency),
                }
            )
        for item in self.config.ph_sensors:
            catalog.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "kind": "ph",
                    "check_frequency": item.check_frequency,
                    "stale_after": self._stale_after(item.check_frequency),
                }
            )
        for item in materialized_analog_sensors(self.config):
            catalog.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "kind": "analog",
                    "check_frequency": item.check_frequency,
                    "stale_after": self._stale_after(item.check_frequency),
                }
            )
        return catalog

    @staticmethod
    def _stale_after(check_frequency: float, activity_timeout: float | None = None) -> float:
        base = max(float(check_frequency) * 3, float(check_frequency) + 5.0, 5.0)
        if activity_timeout is not None:
            base = max(base, float(activity_timeout) * 2)
        return base

    def _sensor_due(self, sensor_id: str, check_frequency: float, now: float, *, stale_after: float | None = None) -> bool:
        self._mark_sensor_stale_if_needed(sensor_id, now)
        due_at = self._sensor_next_due.get(sensor_id, 0.0)
        if now < due_at:
            return False
        frequency = max(0.1, float(check_frequency))
        self._sensor_next_due[sensor_id] = now + frequency
        health = self.state.sensor_health.setdefault(sensor_id, SensorHealth(sensor_id))
        health.last_attempt_ts = now
        health.stale_after_seconds = stale_after if stale_after is not None else self._stale_after(frequency)
        if health.status == "initializing":
            health.status = "initializing"
        return True

    def _mark_sensor_success(self, sensor_id: str, now: float, check_frequency: float, *, stale_after: float | None = None) -> None:
        health = self.state.sensor_health.setdefault(sensor_id, SensorHealth(sensor_id))
        health.status = "online"
        health.worker_state = "running"
        health.data_status = "online"
        health.last_success_ts = now
        health.last_attempt_ts = now
        health.last_error = ""
        health.consecutive_failures = 0
        health.stale_after_seconds = stale_after if stale_after is not None else self._stale_after(check_frequency)
        reading = self.state.readings.get(sensor_id)
        if reading:
            reading.ok = True

    def _mark_sensor_failure(self, sensor_id: str, now: float, exc: Exception, check_frequency: float, *, stale_after: float | None = None) -> None:
        health = self.state.sensor_health.setdefault(sensor_id, SensorHealth(sensor_id))
        health.status = "disconnected" if isinstance(exc, HardwareUnavailable) else "read_error"
        health.worker_state = "running"
        health.data_status = health.status
        health.last_attempt_ts = now
        health.last_error = str(exc)
        health.consecutive_failures += 1
        health.stale_after_seconds = stale_after if stale_after is not None else self._stale_after(check_frequency)
        reading = self.state.readings.get(sensor_id)
        if reading:
            reading.ok = False
        LOGGER.warning("Sensor %s poll failed: %s", sensor_id, exc)
        self.store.log_event("sensor", f"{sensor_id} {health.status}: {exc}", {"id": sensor_id, "status": health.status})

    def _mark_sensor_stale_if_needed(self, sensor_id: str, now: float) -> bool:
        health = self.state.sensor_health.get(sensor_id)
        if not health or not health.last_success_ts or health.status in {"read_error", "disconnected"}:
            return False
        stale_after = health.stale_after_seconds or 30.0
        if now - health.last_success_ts <= stale_after:
            return False
        health.status = "stale"
        health.data_status = "stale"
        health.last_error = f"No successful reading for {now - health.last_success_ts:.1f}s."
        reading = self.state.readings.get(sensor_id)
        if reading:
            reading.ok = False
        return True

    def _sensor_status(self, sensor_id: str, now: float) -> str:
        self._mark_sensor_stale_if_needed(sensor_id, now)
        return self.state.sensor_health.get(sensor_id, SensorHealth(sensor_id)).status

    def _turn_off_equipment_if_on(self, equipment_id: str, *, source: str) -> None:
        current = self.state.equipment.get(equipment_id)
        if current is not None and not current.on:
            return
        try:
            self.set_equipment(equipment_id, False, source=source)
        except Exception as exc:
            LOGGER.critical("Could not fail-safe equipment %s OFF after sensor fault: %s", equipment_id, exc)
            self._activate_alarm(
                f"equipment:{equipment_id}:failsafe",
                f"Could not turn {equipment_id} off after sensor fault: {exc}",
                priority="high",
            )

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            try:
                self._control_loop_iteration(now)
            except Exception as exc:
                LOGGER.exception("Polling loop iteration failed but will continue: %s", exc)
            self._stop.wait(1.0)

    @measured("control.iteration")
    def _control_loop_iteration(self, now: float) -> None:
        equipment_commands: list[tuple[str, bool, str]] = []
        value_logs: list[tuple[str, float | str, str, float]] = []
        events: list[tuple[str, str, dict[str, Any] | None]] = []
        alarms: list[Any] = []
        health_values = self.health.snapshot()
        # A config handoff must not overtake a snapshot and then receive an
        # alarm or ON command from the retired sensor. Workers sample independently.
        with self._config_write_lock:
            self._supervise_sensor_workers()
            snapshots = self._sensor_worker_snapshots()
            self._reconcile_one_wire_release_alarms(snapshots)
            with self._state_lock:
                self._apply_sensor_worker_snapshots_locked(
                    snapshots, now, equipment_commands=equipment_commands, value_logs=value_logs,
                    events=events, alarms=alarms,
                )
            self._apply_control_commands(equipment_commands)
            for alarm in alarms:
                self._register_alarm(alarm)
        with self._state_lock:
            for key, value in health_values.items():
                self.state.readings[f"health_{key}"] = SensorReading(f"health_{key}", round(value, 3), "", ts=now)
                value_logs.append((f"health.{key}", value, "", now))
        self.ato.tick(now)
        self.store.log_samples(value_logs)
        for category, message, metadata in events:
            if category == "alarm_recovered" and metadata is not None:
                self._publish_alarm_event(category, message, metadata)
            else:
                self.store.log_event(category, message, metadata)
        self._sound_buzzer_if_needed(now)
        self._publish_telemetry()
        if now - self._last_polled_log >= self.config.database_poll_seconds:
            self._last_polled_log = now
            self._log_poll_snapshot(now)
        if self.store.prune_if_critical():
            self._activate_alarm("storage:disk", "Primary filesystem free space is below warning threshold.", priority="high")
        else:
            self._resolve_alarm("storage:disk", "Filesystem free space is above the warning threshold.")
        self._save_state()

    def _reconcile_one_wire_release_alarms(self, snapshots: dict[str, SensorWorkerSnapshot]) -> None:
        # A valid reading alone is insufficient: an externally managed overlay
        # can read correctly while the helper still cannot release the pin.
        for snapshot in snapshots.values():
            if snapshot.data_status != "online" or snapshot.metadata.get("crc_valid") is not True:
                continue
            attempt = snapshot.last_finished_monotonic or snapshot.last_attempt_ts
            if attempt <= self._sensor_last_applied_attempt.get(snapshot.sensor_id, 0):
                continue
            bcm_pin = snapshot.metadata.get("bcm_pin")
            if bcm_pin in self._kernel_one_wire_pins and snapshot.metadata.get("overlay_ownership_verified") is True:
                self._resolve_alarm(
                    f"sensor:gpio:{bcm_pin}:release",
                    f"GPIO {bcm_pin} overlay ownership verified and temperature readings restored.",
                )

    def _apply_control_commands(self, commands: list[tuple[str, bool, str]]) -> None:
        for equipment_id, on, source in commands:
            try:
                self.set_equipment(equipment_id, on, source=source)
            except Exception as exc:
                LOGGER.exception("Equipment command failed for %s from %s", equipment_id, source)
                self._activate_alarm(f"equipment:{equipment_id}:{source}",
                                     f"{source} could not command {equipment_id}: {exc}", priority="high")

    def _apply_sensor_worker_snapshots_locked(
        self,
        snapshots: dict[str, SensorWorkerSnapshot],
        now: float,
        *,
        equipment_commands: list[tuple[str, bool, str]],
        value_logs: list[tuple[str, float | str, str, float]],
        events: list[tuple[str, str, dict[str, Any] | None]],
        alarms: list[Any],
    ) -> None:
        for snapshot in snapshots.values():
            self._apply_sensor_health_snapshot_locked(snapshot, now, events=events, alarms=alarms)
        for sensor in materialized_temperature_sensors(self.config):
            snapshot = snapshots.get(sensor.id)
            if snapshot is None:
                continue
            online = snapshot.data_status == "online"
            if not online:
                reading = self.state.readings.get(sensor.id)
                if reading:
                    reading.ok = False
                if sensor.assigned_equipment:
                    self._plan_equipment_off_if_on_locked(
                        sensor.assigned_equipment,
                        "sensor_stale" if snapshot.status == "stale" else "sensor_fault",
                        equipment_commands,
                    )
                continue
            if not self._snapshot_has_new_attempt(snapshot):
                continue
            value = float(snapshot.value)
            self.state.readings[sensor.id] = SensorReading(sensor.id, round(value, 3), "F", ts=snapshot.last_success_ts or now)
            value_logs.append((f"temperature.{sensor.id}", value, "F", snapshot.last_success_ts or now))
            alarm = AlertEvaluator.temperature_alarm(sensor, value, now)
            if alarm:
                alarms.append(alarm)
            else:
                self._resolve_alarm(f"temperature:{sensor.id}", f"{sensor.name} returned to its temperature range.", events=events)
            if sensor.assigned_equipment:
                current = self.state.equipment.get(sensor.assigned_equipment, EquipmentState(sensor.assigned_equipment, False)).on
                desired = ThermalController.evaluate(sensor, value, current)
                if desired != current:
                    equipment_commands.append((sensor.assigned_equipment, desired, "thermal"))
        for sensor in self.config.ph_sensors:
            snapshot = snapshots.get(sensor.id)
            if snapshot is None:
                continue
            if snapshot.data_status != "online":
                reading = self.state.readings.get(sensor.id)
                if reading:
                    reading.ok = False
                continue
            if self._snapshot_has_new_attempt(snapshot):
                value = float(snapshot.value)
                self.state.readings[sensor.id] = SensorReading(sensor.id, round(value, 3), "pH", ts=snapshot.last_success_ts or now)
                value_logs.append((f"ph.{sensor.id}", value, "pH", snapshot.last_success_ts or now))
        for sensor in materialized_analog_sensors(self.config):
            snapshot = snapshots.get(sensor.id)
            if snapshot is None:
                continue
            if snapshot.data_status != "online":
                reading = self.state.readings.get(sensor.id)
                if reading:
                    reading.ok = False
                continue
            if self._snapshot_has_new_attempt(snapshot):
                value = float(snapshot.value)
                self.state.readings[sensor.id] = SensorReading(sensor.id, round(value, 3), sensor.unit, ts=snapshot.last_success_ts or now)
                value_logs.append((f"analog.{sensor.id}", value, sensor.unit, snapshot.last_success_ts or now))
        for sensor in materialized_water_level_sensors(self.config):
            snapshot = snapshots.get(sensor.id)
            if snapshot is None:
                continue
            new_attempt = self._snapshot_has_new_attempt(snapshot)
            if snapshot.data_status != "online":
                previous = self.state.water_levels.get(sensor.id)
                self.state.water_levels[sensor.id] = LevelState.UNKNOWN
                if previous != LevelState.UNKNOWN and new_attempt:
                    self._level_since[sensor.id] = now
                    events.append(("water_level", f"{sensor.name} read error; state set to unknown.", {"id": sensor.id}))
                continue
            if not new_attempt:
                continue
            level = LevelState(snapshot.value)
            previous = self.state.water_levels.get(sensor.id)
            self.state.water_levels[sensor.id] = level
            if previous != level:
                self._level_since[sensor.id] = now
                events.append(("water_level", f"{sensor.name} changed to {level.value}.", {"id": sensor.id}))
            observed_since = self._level_since.setdefault(sensor.id, now)
            alarm = AlertEvaluator.water_alarm(replace(sensor, current_state=level), observed_since, now)
            if alarm:
                alarms.append(alarm)
            elif level == sensor.desired_state:
                self._resolve_alarm(f"water:{sensor.id}", f"{sensor.name} returned to {level.value}.", events=events)
            value_logs.append((f"water.{sensor.id}", level.value, "", snapshot.last_success_ts or now))

    def _apply_sensor_health_snapshot_locked(
        self,
        snapshot: SensorWorkerSnapshot,
        now: float,
        *,
        events: list[tuple[str, str, dict[str, Any] | None]],
        alarms: list[Any],
    ) -> None:
        health = self.state.sensor_health.setdefault(snapshot.sensor_id, SensorHealth(snapshot.sensor_id))
        previous_status = health.status
        health.status = snapshot.status
        health.worker_state = snapshot.worker_state
        health.data_status = snapshot.data_status
        health.last_attempt_ts = snapshot.last_attempt_ts
        health.last_success_ts = snapshot.last_success_ts
        health.read_duration_seconds = snapshot.read_duration_seconds
        health.next_scheduled_ts = snapshot.next_scheduled_ts
        health.last_error = snapshot.error
        health.consecutive_failures = snapshot.consecutive_failures
        health.stale_after_seconds = snapshot.stale_after_seconds
        health.diagnostics = dict(snapshot.metadata)
        alarm_id = f"sensor:{snapshot.sensor_id}"
        if snapshot.status == "online":
            self._resolve_alarm(alarm_id, f"{snapshot.sensor_id} recovered.", events=events)
            return
        if snapshot.status in {"initializing", "starting"}:
            return
        if previous_status != snapshot.status:
            events.append(
                (
                    "sensor",
                    f"{snapshot.sensor_id} {snapshot.status}: {snapshot.error or 'no valid reading'}",
                    {"id": snapshot.sensor_id, "status": snapshot.status},
                )
            )
        existing = self.state.alarms.get(alarm_id)
        if existing and existing.active and existing.message.endswith(snapshot.error):
            return
        message = f"{snapshot.sensor_id} sensor {snapshot.status}: {snapshot.error or 'no valid reading'}"
        alarms.append(AlarmState(alarm_id, message, AlarmPriority.WARNING, first_seen=now))

    def _snapshot_has_new_attempt(self, snapshot: SensorWorkerSnapshot) -> bool:
        # A new attempt may still contain the last completed value. Use its
        # completion marker, even when an overrunning worker is reading again.
        marker = snapshot.last_finished_monotonic
        if not marker:
            # Compatibility with synthetic/legacy snapshots lacking completion
            # markers; real workers always publish one on success or failure.
            if not snapshot.last_attempt_ts or snapshot.worker_state == "reading":
                return False
            marker = snapshot.last_attempt_ts
        if marker <= self._sensor_last_applied_attempt.get(snapshot.sensor_id, 0.0):
            return False
        self._sensor_last_applied_attempt[snapshot.sensor_id] = marker
        return True

    def _plan_equipment_off_if_on_locked(
        self,
        equipment_id: str,
        source: str,
        equipment_commands: list[tuple[str, bool, str]],
    ) -> None:
        current = self.state.equipment.get(equipment_id)
        if current is not None and not current.on:
            return
        equipment_commands.append((equipment_id, False, source))

    def _plan_ato_locked(
        self,
        now: float,
        *,
        equipment_commands: list[tuple[str, bool, str]],
        alarms: list[Any],
        notifications: list[Any],
    ) -> None:
        equipment_ids = {item.id for item in self.config.equipment}
        for profile in self.config.ato:
            should_run, ato_state, alarm = ATOController.evaluate(profile, self.state, now)
            current = self.state.equipment.get(profile.assigned_actuator, EquipmentState(profile.assigned_actuator, False)).on
            if profile.assigned_actuator in equipment_ids and should_run != current:
                equipment_commands.append((profile.assigned_actuator, should_run, "ato"))
            if alarm:
                alarms.append(alarm)
                notifications.append(alarm)
            self.state.ato[profile.id] = ato_state

    def _poll_temperature(self, now: float) -> None:
        for sensor in materialized_temperature_sensors(self.config):
            stale_after = self._stale_after(sensor.check_frequency)
            if not self._sensor_due(sensor.id, sensor.check_frequency, now, stale_after=stale_after):
                if sensor.assigned_equipment and self._sensor_status(sensor.id, now) == "stale":
                    self._turn_off_equipment_if_on(sensor.assigned_equipment, source="sensor_stale")
                continue
            try:
                value = self._read_temperature(sensor)
            except Exception as exc:
                self._mark_sensor_failure(sensor.id, now, exc, sensor.check_frequency, stale_after=stale_after)
                if sensor.assigned_equipment:
                    self._turn_off_equipment_if_on(sensor.assigned_equipment, source="sensor_fault")
                continue
            self.state.readings[sensor.id] = SensorReading(sensor.id, round(value, 3), "F", ts=now)
            self._mark_sensor_success(sensor.id, now, sensor.check_frequency, stale_after=stale_after)
            self.store.log_value(f"temperature.{sensor.id}", value, unit="F", ts=now)
            alarm = AlertEvaluator.temperature_alarm(sensor, value, now)
            if alarm:
                self._register_alarm(alarm)
            elif f"temperature:{sensor.id}" in self.state.alarms:
                self.state.alarms[f"temperature:{sensor.id}"].active = False
            if sensor.assigned_equipment:
                current = self.state.equipment.get(sensor.assigned_equipment, EquipmentState(sensor.assigned_equipment, False)).on
                desired = ThermalController.evaluate(sensor, value, current)
                if desired != current:
                    try:
                        self.set_equipment(sensor.assigned_equipment, desired, source="thermal")
                    except Exception as exc:
                        LOGGER.exception("Thermal equipment command failed for %s: %s", sensor.assigned_equipment, exc)
                        self._activate_alarm(
                            f"equipment:{sensor.assigned_equipment}:thermal",
                            f"Thermal control could not command {sensor.assigned_equipment}: {exc}",
                            priority="high",
                        )

    def _read_temperature(self, sensor) -> float:
        value, _metadata = self._read_temperature_with_metadata(sensor)
        return value

    def _read_temperature_with_metadata(
        self,
        sensor,
        *,
        stop_event: threading.Event | None = None,
    ) -> tuple[float, dict[str, Any]]:
        if stop_event is not None and stop_event.is_set():
            raise HardwareUnavailable("Temperature read cancelled during sensor shutdown.")
        if sensor.driver == TemperatureDriver.ONE_WIRE_BUS:
            if sensor.sense_port is not None:
                port = SENSE_PORTS[sensor.sense_port]
                if stop_event is None:
                    reading = self.temperature_reader.read_one_wire_gpio_detailed(port.digital_bcm)
                else:
                    reading = self.temperature_reader.read_one_wire_gpio_detailed(port.digital_bcm, stop_event=stop_event)
                metadata = reading.metadata()
                metadata["sense_port"] = sensor.sense_port
                return reading.fahrenheit, metadata
            raise HardwareUnavailable(f"Kernel 1-Wire sensor {sensor.id} is not assigned to a fixed sense-port GPIO.")
        return self.temperature_reader.read_host_cpu(), {"driver": "host_cpu"}

    def _read_temperature_threadsafe(self, sensor) -> float:
        value, _metadata = self._read_temperature_with_metadata_threadsafe(sensor)
        return value

    def _read_temperature_with_metadata_threadsafe(
        self,
        sensor,
        *,
        stop_event: threading.Event | None = None,
    ) -> tuple[float, dict[str, Any]]:
        if sensor.driver == TemperatureDriver.HOST_CPU:
            return self._read_temperature_with_metadata(sensor, stop_event=stop_event)
        if sensor.driver == TemperatureDriver.ONE_WIRE_BUS:
            return self._read_temperature_with_metadata(sensor, stop_event=stop_event)
        with self._gpio_lock:
            return self._read_temperature_with_metadata(sensor, stop_event=stop_event)

    def _poll_ph(self, now: float) -> None:
        for sensor in self.config.ph_sensors:
            stale_after = self._stale_after(sensor.check_frequency)
            if not self._sensor_due(sensor.id, sensor.check_frequency, now, stale_after=stale_after):
                continue
            try:
                value = self.ph_sensor.read_ph()
            except Exception as exc:
                self._mark_sensor_failure(sensor.id, now, exc, sensor.check_frequency, stale_after=stale_after)
                continue
            self.state.readings[sensor.id] = SensorReading(sensor.id, round(value, 3), "pH", ts=now)
            self._mark_sensor_success(sensor.id, now, sensor.check_frequency, stale_after=stale_after)
            self.store.log_value(f"ph.{sensor.id}", value, unit="pH", ts=now)

    def _poll_water_levels(self, now: float) -> None:
        for sensor in materialized_water_level_sensors(self.config):
            stale_after = self._stale_after(sensor.check_frequency, sensor.activity_timeout)
            if not self._sensor_due(sensor.id, sensor.check_frequency, now, stale_after=stale_after):
                if self._sensor_status(sensor.id, now) == "stale":
                    self.state.water_levels[sensor.id] = LevelState.UNKNOWN
                continue
            try:
                if sensor.driver == WaterLevelDriver.BINARY:
                    level = self._binary_readers[sensor.id].read_state()
                elif sensor.driver == WaterLevelDriver.HYDROS_SKIMMER:
                    sample = self._read_skimmer(sensor, self._stop)
                    if sample.data_status != "online":
                        raise HardwareUnavailable(sample.error)
                    level = LevelState(sample.value)
                else:
                    reader = self._hydros_readers.get(sensor.id)
                    if reader is None:
                        raise HardwareUnavailable(f"HYDROS PWM reader is unavailable for {sensor.id}.")
                    level = reader.read_state(stop_event=self._stop)
            except Exception as exc:
                self._mark_sensor_failure(sensor.id, now, exc, sensor.check_frequency, stale_after=stale_after)
                previous = self.state.water_levels.get(sensor.id)
                self.state.water_levels[sensor.id] = LevelState.UNKNOWN
                sensor.current_state = LevelState.UNKNOWN
                if previous != LevelState.UNKNOWN:
                    self._level_since[sensor.id] = now
                    self.store.log_event("water_level", f"{sensor.name} read error; state set to unknown.", {"id": sensor.id})
                continue
            previous = self.state.water_levels.get(sensor.id)
            self.state.water_levels[sensor.id] = level
            sensor.current_state = level
            self._mark_sensor_success(sensor.id, now, sensor.check_frequency, stale_after=stale_after)
            if previous != level:
                self._level_since[sensor.id] = now
                self.store.log_event("water_level", f"{sensor.name} changed to {level.value}.", {"id": sensor.id})
            observed_since = self._level_since.setdefault(sensor.id, now)
            alarm = AlertEvaluator.water_alarm(sensor, observed_since, now)
            if alarm:
                self._register_alarm(alarm)
            self.store.log_value(f"water.{sensor.id}", level.value, ts=now)

    def _poll_health(self, now: float) -> None:
        for key, value in self.health.snapshot().items():
            self.state.readings[f"health_{key}"] = SensorReading(f"health_{key}", round(value, 3), "", ts=now)
            self.store.log_value(f"health.{key}", value, ts=now)

    def _evaluate_ato(self, now: float) -> None:
        self.ato.tick(now)

    def _register_alarm(self, alarm) -> None:
        with self._state_lock:
            existing = self.state.alarms.get(alarm.id)
            started = not existing or not existing.active
            severity_changed = existing is not None and existing.active and existing.priority != alarm.priority
            if existing and existing.active:
                alarm.first_seen = existing.first_seen
                alarm.last_notified = existing.last_notified
            self.state.alarms[alarm.id] = alarm
        if started or severity_changed:
            self._publish_alarm_event("alarm", alarm.message, {"id": alarm.id, "priority": alarm.priority.value})
        else:
            self.mqtt.publish(f"alerts/{alarm.id}", {"active": True, "message": alarm.message, "priority": alarm.priority.value})
        if not self.config.buzzer.alarm_enabled:
            return
        if self.notifications.should_send(alarm.id, 300):
            self._notify("Loggerhead alarm", alarm.message)
            alarm.last_notified = time.time()

    def _resolve_alarm(
        self, alarm_id: str, message: str, *, events: list[tuple[str, str, dict[str, Any] | None]] | None = None,
    ) -> None:
        with self._state_lock:
            alarm = self.state.alarms.get(alarm_id)
            if alarm is None or not alarm.active:
                return
            alarm.active = False
            self._restart_suppressed_alarm_ids.discard(alarm_id)
            self.notifications.last_sent.pop(alarm_id, None)
            details = {"id": alarm.id, "priority": alarm.priority.value, "fault": alarm.message, "first_seen": alarm.first_seen}
        if events is not None:
            events.append(("alarm_recovered", message, details))
        else:
            self._publish_alarm_event("alarm_recovered", message, details)

    def _publish_alarm_event(self, category: str, message: str, details: dict[str, Any]) -> None:
        try:
            self.store.log_event(category, message, details)
        except sqlite3.Error:
            LOGGER.exception("Could not record %s for %s.", category, details["id"])
        self.mqtt.publish(f"alerts/{details['id']}", {
            "active": category == "alarm", "message": message, "priority": details["priority"],
        })

    def _activate_alarm(self, alarm_id: str, message: str, *, priority: str = "warning") -> None:
        from .hardware import AlarmPriority
        from .state import AlarmState

        self._register_alarm(AlarmState(alarm_id, message, AlarmPriority(priority), first_seen=time.time()))

    def _handle_manual_prime_limit(self, profile: StepperProfile, result) -> None:
        reason_text = "time limit" if result.reason == "max_seconds" else "step limit"
        message = f"{profile.name} manual priming stopped at {result.steps_sent} steps after reaching the {reason_text}."
        LOGGER.info(message)
        with self._state_lock:
            existing = self.state.alarms.get(f"stepper:{profile.id}:prime-limit")
            if existing:
                existing.active = False
        self.store.log_event(
            "dosing",
            message,
            {
                "id": profile.id,
                "steps": result.steps_sent,
                "reason": result.reason,
                "event": "manual_prime_limit",
            },
        )
        self.mqtt.publish(
            f"dosing/{profile.id}/prime-limit",
            {
                "id": profile.id,
                "steps": result.steps_sent,
                "reason": result.reason,
                "message": message,
                "ts": time.time(),
            },
            retain=False,
        )
        self._quick_buzzer_chirp()

    def _quick_buzzer_chirp(self) -> None:
        if (
            self._stop.is_set()
            or not self.config.buzzer.enabled
            or not self.config.buzzer.alarm_enabled
            or time.time() < self.state.buzzer_muted_until
        ):
            return
        if self._active_audible_alarm_ids():
            return

        def chirp() -> None:
            try:
                self.buzzer.sound(AlarmPriority.INFO)
                self._stop.wait(self.MANUAL_PRIME_LIMIT_CHIRP_SECONDS)
            finally:
                self._sound_buzzer_if_needed(time.time())

        threading.Thread(target=chirp, name="prime-limit-chirp", daemon=True).start()

    def _sound_buzzer_if_needed(self, now: float) -> None:
        active_ids = self._active_audible_alarm_ids()
        self._restart_suppressed_alarm_ids.intersection_update(active_ids)
        active = [
            alarm
            for alarm in self.state.alarms.values()
            if alarm.id in active_ids and alarm.id not in self._restart_suppressed_alarm_ids
        ]
        if not self.config.buzzer.enabled or not self.config.buzzer.alarm_enabled or not active or now < self.state.buzzer_muted_until:
            self.buzzer.stop()
            return
        self.buzzer.sound(max((alarm.priority for alarm in active), key=lambda p: ["info", "warning", "high", "critical"].index(p.value)))

    def _active_audible_alarm_ids(self) -> set[str]:
        return {
            alarm.id
            for alarm in self.state.alarms.values()
            if alarm.active and alarm.priority.value in {"high", "critical"}
        }

    def _poll_analog(self, now: float) -> None:
        for sensor in materialized_analog_sensors(self.config):
            stale_after = self._stale_after(sensor.check_frequency)
            if not self._sensor_due(sensor.id, sensor.check_frequency, now, stale_after=stale_after):
                continue
            try:
                port = SENSE_PORTS[sensor.sense_port]
                raw = self.analog_reader.read_voltage(port.ads1115_address, port.analog_channel)
                value = raw * sensor.scale + sensor.offset
            except Exception as exc:
                self._mark_sensor_failure(sensor.id, now, exc, sensor.check_frequency, stale_after=stale_after)
                continue
            self.state.readings[sensor.id] = SensorReading(sensor.id, round(value, 3), sensor.unit, ts=now)
            self._mark_sensor_success(sensor.id, now, sensor.check_frequency, stale_after=stale_after)
            self.store.log_value(f"analog.{sensor.id}", value, unit=sensor.unit, ts=now)

    def _publish_telemetry(self) -> None:
        if not self.mqtt.client:
            return
        self.mqtt.publish("state", self.status(), retain=False)

    def _log_poll_snapshot(self, now: float) -> None:
        with self._state_lock:
            values = [(f"snapshot.{key}", reading.value, reading.unit, now)
                      for key, reading in self.state.readings.items() if reading.ok]
            values.extend((f"equipment.{key}", int(state.on), "", now) for key, state in self.state.equipment.items())
        self.store.log_samples(values)

    def _equipment_profile(self, equipment_id: str) -> EquipmentProfile:
        for item in self.config.equipment:
            if item.id == equipment_id:
                return item
        raise KeyError(equipment_id)

    def _notify(self, title: str, message: str) -> None:
        if not self.config.buzzer.alarm_enabled:
            return
        self.telegram.send(message)
        self.ha_notifier.send(title, message)
        self.mqtt.publish("alerts/latest", {"title": title, "message": message, "ts": time.time()}, retain=False)

    def _sensor_catalog(self) -> list[dict[str, Any]]:
        catalog = []
        for item in materialized_water_level_sensors(self.config):
            catalog.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "kind": "water",
                    "main": True,
                    "desired": item.desired_state.value,
                    "check_frequency": item.check_frequency,
                    "stale_after": self._stale_after(item.check_frequency, item.activity_timeout),
                }
            )
        for item in materialized_temperature_sensors(self.config):
            catalog.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "kind": "temperature",
                    "main": item.driver != TemperatureDriver.HOST_CPU,
                    "check_frequency": item.check_frequency,
                    "stale_after": self._stale_after(item.check_frequency),
                }
            )
        for item in self.config.ph_sensors:
            catalog.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "kind": "ph",
                    "main": True,
                    "check_frequency": item.check_frequency,
                    "stale_after": self._stale_after(item.check_frequency),
                }
            )
        for item in materialized_analog_sensors(self.config):
            catalog.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "kind": "analog",
                    "main": True,
                    "check_frequency": item.check_frequency,
                    "stale_after": self._stale_after(item.check_frequency),
                }
            )
        return catalog

    def _diagnostics_loop(self) -> None:
        while not self._stop.is_set():
            self._refresh_stepper_diagnostics()
            self._stop.wait(10.0)

    @measured("diagnostics.iteration")
    def _refresh_stepper_diagnostics(self) -> None:
        for item in self.config.steppers:
            if self._stop.is_set():
                return
            with self._state_lock:
                moving = self.state.stepper_active or any(self.state.manual_priming.values())
            if moving:
                return
            try:
                assignment = require_stepper(item.assignment)
                diagnostics = self.uart.diagnostics(assignment.uart_address)
            except Exception as exc:
                diagnostics = {"error": str(exc)}
            diagnostics = {**diagnostics, "sampled_at": time.time()}
            with self._diagnostics_lock:
                self._stepper_diagnostics[item.id] = diagnostics

    def _diagnostics(self) -> dict[str, Any]:
        with self._diagnostics_lock:
            stepper_diagnostics = {
                item.id: dict(self._stepper_diagnostics.get(item.id, {"status": "initializing"}))
                for item in self.config.steppers
            }
        return {
            "steppers": stepper_diagnostics,
            "sensor_workers": {key: asdict(value) for key, value in self._sensor_worker_snapshots().items()},
            "hydros_pwm": {
                key: reader.diagnostics()
                for key, reader in self._hydros_readers.copy().items()
            },
            "buzzer_alarm_enabled": self.config.buzzer.alarm_enabled,
            "mqtt_enabled": self.config.mqtt.enabled,
            "telegram_enabled": self.config.telegram.enabled,
            "home_assistant_notify_enabled": self.config.home_assistant_notify.enabled,
        }
