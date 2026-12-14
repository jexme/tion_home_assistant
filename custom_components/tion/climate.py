"""Support for Tion Breezer climate entity."""

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_WHOLE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Сколько секунд держать значение, отправленное из HA, пока облако его не подтвердит.
# Облако Tion применяет команды с задержкой до 2–3 минут: если вернуть облачное
# значение раньше, интерфейс «откатывается» на старое состояние.
PENDING_TIMEOUT = 240.0

# Пауза перед отправкой: несколько вызовов подряд (уставка + режим) уходят одной командой.
APPLY_DEBOUNCE = 0.5

# Ключи, которые подтверждаются по данным бризера из облака.
_DEVICE_KEYS = ("is_on", "heater_enabled", "t_set", "speed")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Настройка платформы climate на основе записи конфигурации."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: DataUpdateCoordinator = data["coordinator"]
    api = data["api"]

    entities = []
    # Обходим все локации и устройства, чтобы найти бризеры
    for location in coordinator.data:
        for zone in location.get("zones", []):
            for device in zone.get("devices", []):
                dev_type = device.get("type", "")
                if "breezer" in dev_type or "O2" in dev_type:
                    entities.append(
                        TionClimateEntity(
                            coordinator,
                            api,
                            device["guid"],
                            device["name"],
                            dev_type,
                            zone["guid"],
                        )
                    )

    async_add_entities(entities)


class TionClimateEntity(CoordinatorEntity, ClimateEntity):
    """Представление бризера Tion как климатической сущности HA."""

    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_precision = PRECISION_WHOLE

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        api,
        guid: str,
        name: str,
        device_type: str,
        zone_guid: str,
    ) -> None:
        """Инициализация сущности."""
        super().__init__(coordinator)
        self._api = api
        self._guid = guid
        self._name = name
        self._device_type = device_type
        self._zone_guid = zone_guid

        # Уникальный ID в HA
        self._attr_unique_id = f"tion_breezer_{guid}"

        # Поддерживаемые функции
        self._attr_supported_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )

        # Список доступных режимов HVAC
        self._attr_hvac_modes = [HVACMode.OFF, HVACMode.FAN_ONLY, HVACMode.HEAT]

        # Значения, отправленные из HA и еще не подтвержденные облаком: ключ -> (значение, время).
        # Используются и для отображения, и при сборке следующей команды, но только пока свежие.
        # Старые значения нельзя подмешивать в новые команды: иначе, например, смена уставки
        # заново выключает подогрев, включенный из приложения или другой командой.
        self._pending: Dict[str, tuple] = {}
        self._dirty: set = set()
        self._apply_scheduled = False
        self._apply_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        """Возвращает имя устройства."""
        return self._name

    @property
    def device_info(self) -> DeviceInfo:
        """Информация об устройстве для связывания сущностей."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._guid)},
            name=self._name,
            manufacturer="Tion",
            model=self._device_type.capitalize(),
        )

    def _get_device_data(self) -> Optional[Dict[str, Any]]:
        """Ищет данные текущего устройства в кэше координатора."""
        for location in self.coordinator.data:
            for zone in location.get("zones", []):
                for device in zone.get("devices", []):
                    if device.get("guid") == self._guid:
                        return device
        return None

    def _get_zone_data(self) -> Optional[Dict[str, Any]]:
        """Ищет данные текущей зоны в кэше координатора."""
        for location in self.coordinator.data:
            for zone in location.get("zones", []):
                if zone.get("guid") == self._zone_guid:
                    return zone
        return None


    # --- Неподтвержденные значения ---

    def _set_pending(self, **values: Any) -> None:
        now = time.time()
        for key, value in values.items():
            self._pending[key] = (value, now)

    def _pending_value(self, key: str, default: Any = None) -> Any:
        """Возвращает неподтвержденное значение, если оно еще свежее, иначе default."""
        item = self._pending.get(key)
        if item is None:
            return default
        value, ts = item
        if time.time() - ts >= PENDING_TIMEOUT:
            self._pending.pop(key, None)
            return default
        return value

    def _has_pending(self, key: str) -> bool:
        marker = object()
        return self._pending_value(key, marker) is not marker

    def _confirm_pending(self) -> None:
        """Снимает неподтвержденные значения, которые облако уже показывает."""
        data = self._get_device_data()
        device_data = data.get("data", {}) if data else {}
        for key in _DEVICE_KEYS:
            item = self._pending.get(key)
            if item is None or key not in device_data:
                continue
            cloud = device_data.get(key)
            try:
                same = float(cloud) == float(item[0])
            except (TypeError, ValueError):
                same = cloud == item[0]
            if same:
                self._pending.pop(key, None)

        item = self._pending.get("fan_mode_opt")
        if item is not None:
            zone = self._get_zone_data()
            mode_data = zone.get("mode", {}) if zone else {}
            current_mode = mode_data.get("current") if isinstance(mode_data, dict) else mode_data
            if (item[0] == "Auto") == (current_mode == "auto"):
                self._pending.pop("fan_mode_opt", None)

    def _handle_coordinator_update(self) -> None:
        """Новые данные из облака: снимаем подтвержденные значения и обновляем состояние."""
        self._confirm_pending()
        super()._handle_coordinator_update()

    # --- Свойства климатической сущности ---

    @property
    def is_on(self) -> bool:
        """Возвращает статус питания (включен или выключен)."""
        if self._has_pending("is_on"):
            return self._pending_value("is_on")

        # Если зона в режиме auto, бризер логически включен (управляется MagicAir),
        # даже если сейчас он физически остановился (is_on = False, speed = 0).
        zone = self._get_zone_data()
        if zone:
            mode_data = zone.get("mode", {})
            if isinstance(mode_data, dict):
                if mode_data.get("current") == "auto":
                    return True

        data = self._get_device_data()
        if data:
            return data.get("data", {}).get("is_on", False)
        return False

    @property
    def hvac_mode(self) -> HVACMode:
        """Возвращает текущий режим HVAC."""
        if not self.is_on:
            return HVACMode.OFF

        if self._has_pending("heater_enabled"):
            return HVACMode.HEAT if self._pending_value("heater_enabled") else HVACMode.FAN_ONLY

        data = self._get_device_data()
        if data:
            heater_enabled = data.get("data", {}).get("heater_enabled", False)
            return HVACMode.HEAT if heater_enabled else HVACMode.FAN_ONLY

        return HVACMode.OFF

    @property
    def target_temperature(self) -> Optional[float]:
        """Возвращает целевую температуру."""
        if self._has_pending("t_set"):
            return self._pending_value("t_set")

        data = self._get_device_data()
        if data:
            return data.get("data", {}).get("t_set")
        return None

    @property
    def current_temperature(self) -> Optional[float]:
        """Возвращает температуру выходящего воздуха (t_out) как текущую температуру."""
        data = self._get_device_data()
        if data:
            return data.get("data", {}).get("t_out")
        return None

    @property
    def fan_mode(self) -> Optional[str]:
        """Возвращает текущую скорость вентилятора или Auto."""
        if self._has_pending("fan_mode_opt"):
            return self._pending_value("fan_mode_opt")
        if self._has_pending("speed"):
            return str(self._pending_value("speed"))

        # Проверяем, не в авто ли режиме находится зона
        zone = self._get_zone_data()
        if zone:
            mode_data = zone.get("mode", {})
            if isinstance(mode_data, dict):
                if mode_data.get("current") == "auto":
                    return "Auto"

        data = self._get_device_data()
        if data:
            if not data.get("data", {}).get("is_on", True):
                return "Auto"
            return str(int(data.get("data", {}).get("speed", 1)))
        return "Auto"

    @property
    def fan_modes(self) -> Optional[List[str]]:
        """Возвращает список поддерживаемых скоростей."""
        data = self._get_device_data()
        if data:
            max_speed = data.get("max_speed", 6)
            return ["Auto"] + [str(i) for i in range(1, max_speed + 1)]
        return ["Auto", "1", "2", "3", "4", "5", "6"]

    @property
    def min_temp(self) -> float:
        """Возвращает минимальную целевую температуру."""
        data = self._get_device_data()
        if data:
            return data.get("t_min", 0.0)
        return 0.0

    @property
    def max_temp(self) -> float:
        """Возвращает максимальную целевую температуру."""
        data = self._get_device_data()
        if data:
            return data.get("t_max", 30.0)
        return 30.0

    # --- Методы управления ---

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Установка нового режима работы."""
        _LOGGER.debug("Установка режима HVAC: %s", hvac_mode)

        if hvac_mode == HVACMode.OFF:
            self._pending.pop("fan_mode_opt", None)
            self._pending.pop("speed", None)
            self._set_pending(is_on=False)
            changed = {"is_on"}
        else:
            was_off = not self.is_on
            self._set_pending(is_on=True, heater_enabled=(hvac_mode == HVACMode.HEAT))
            changed = {"is_on", "heater_enabled"}
            if was_off:
                # При включении выставляем режим Auto по умолчанию
                self._pending.pop("speed", None)
                self._set_pending(fan_mode_opt="Auto")
                changed.add("fan_mode_opt")
            # Если бризер уже работает, скорость не трогаем: ее берем из облака.

        self.async_write_ha_state()
        self._schedule_apply(changed)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Установка скорости вентилятора."""
        _LOGGER.debug("Установка скорости вентилятора: %s", fan_mode)

        changed = {"fan_mode_opt"}
        if fan_mode != "Auto":
            try:
                speed = int(fan_mode)
            except ValueError:
                speed = 1
            self._set_pending(fan_mode_opt=fan_mode, speed=speed, is_on=(speed > 0))
            changed |= {"speed", "is_on"}
        else:
            self._pending.pop("speed", None)
            self._set_pending(fan_mode_opt=fan_mode)
            if not self.is_on:
                self._set_pending(is_on=True)
                changed.add("is_on")

        self.async_write_ha_state()
        self._schedule_apply(changed)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Установка целевой температуры."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return

        _LOGGER.debug("Установка целевой температуры: %s", temperature)
        self._set_pending(t_set=int(temperature + 0.5))
        self.async_write_ha_state()
        self._schedule_apply({"t_set"})

    async def async_turn_on(self) -> None:
        """Включение бризера."""
        await self.async_set_hvac_mode(HVACMode.FAN_ONLY)

    async def async_turn_off(self) -> None:
        """Выключение бризера."""
        await self.async_set_hvac_mode(HVACMode.OFF)

    # --- Логика отправки изменений ---

    def _schedule_apply(self, changed: set) -> None:
        """Ставит отправку в очередь; вызовы подряд объединяются в одну команду."""
        self._dirty |= changed
        if self._apply_scheduled:
            return
        self._apply_scheduled = True
        self.hass.async_create_task(self._async_apply_changes())

    async def _async_apply_changes(self) -> None:
        """Собирает команду из облачного состояния и свежих значений из HA и отправляет ее."""
        await asyncio.sleep(APPLY_DEBOUNCE)
        async with self._apply_lock:
            self._apply_scheduled = False
            changed, self._dirty = self._dirty, set()
            if not changed:
                return
            await self._async_send(changed)

    async def _async_send(self, changed: set) -> None:
        data = self._get_device_data()
        if not data:
            return

        device_data = data.get("data", {})

        # Берем облачное состояние и переопределяем только свежими значениями из HA
        is_on = self._pending_value("is_on", device_data.get("is_on", False))
        speed = int(self._pending_value("speed", device_data.get("speed", 1)) or 0)
        if not is_on:
            speed = 0
        fan_mode_opt = self._pending_value("fan_mode_opt")

        zone_data = self._get_zone_data()
        if zone_data:
            zone_mode_data = zone_data.get("mode", {})
            current_mode = zone_mode_data.get("current") if isinstance(zone_mode_data, dict) else zone_mode_data
            auto_set = zone_mode_data.get("auto_set", {}) if isinstance(zone_mode_data, dict) else {}
            current_co2 = int(auto_set.get("co2", 900)) if isinstance(auto_set, dict) else 900

            if not is_on:
                # Если выключаем бризер, зона обязательно должна быть в ручном (manual) режиме,
                # иначе MagicAir (авторежим) сразу же включит его обратно.
                if current_mode == "auto":
                    _LOGGER.info("Выключение бризера: зона %s в авторежиме. Переключаем в ручной...", self._zone_guid)
                    try:
                        await self._api.async_send_zone_mode(self._zone_guid, {"mode": "manual", "co2": current_co2})
                        if isinstance(zone_mode_data, dict):
                            zone_mode_data["current"] = "manual"
                    except Exception as zone_err:
                        _LOGGER.error("Не удалось переключить зону %s в ручной режим при выключении: %s", self._zone_guid, zone_err)
            elif "fan_mode_opt" in changed and fan_mode_opt == "Auto":
                # Если выбрали Auto, переводим зону в авто
                _LOGGER.info("Переключаем зону %s в авторежим", self._zone_guid)
                try:
                    await self._api.async_send_zone_mode(self._zone_guid, {"mode": "auto", "co2": current_co2})
                    if isinstance(zone_mode_data, dict):
                        zone_mode_data["current"] = "auto"
                except Exception as zone_err:
                    _LOGGER.error("Не удалось переключить зону %s в авторежим: %s", self._zone_guid, zone_err)

                # Если менялся только режим вентилятора на Auto, не шлем команду на бризер (им управляет станция)
                if changed == {"fan_mode_opt"}:
                    await asyncio.sleep(4.0)
                    await self.coordinator.async_request_refresh()
                    return
            elif "fan_mode_opt" in changed and fan_mode_opt in [str(i) for i in range(1, 7)]:
                # Если выбрана ручная скорость, проверяем, не в авторежиме ли зона
                if current_mode == "auto":
                    _LOGGER.info("Зона %s находится в авторежиме. Переключаем в ручной...", self._zone_guid)
                    try:
                        await self._api.async_send_zone_mode(self._zone_guid, {"mode": "manual", "co2": current_co2})
                        if isinstance(zone_mode_data, dict):
                            zone_mode_data["current"] = "manual"
                    except Exception as zone_err:
                        _LOGGER.error("Не удалось переключить зону %s в ручной режим: %s", self._zone_guid, zone_err)

        heater_enabled = self._pending_value("heater_enabled", device_data.get("heater_enabled", False))
        t_set = self._pending_value("t_set", device_data.get("t_set", 20))

        is_4s = "4s" in self._device_type.lower()
        heater_mode = "heat"
        if not heater_enabled and is_4s:
            heater_mode = "maintenance"

        # Формируем пакет параметров для отправки в Tion API
        command_data = {
            "is_on": is_on,
            "heater_enabled": heater_enabled,
            "heater_mode": heater_mode,
            "t_set": int(t_set),
            "speed": speed if speed > 0 else 1,  # В API Tion выключенный статус регулируется is_on, а скорость > 0
            "speed_min_set": int(device_data.get("speed_min_set", 0)),
            "speed_max_set": int(device_data.get("speed_max_set", data.get("max_speed", 6))),
        }

        # Если задан ручной режим, добавляем управление заслонкой (gate)
        gate = device_data.get("gate")
        if gate is not None:
            command_data["gate"] = gate

        try:
            # Асинхронно отправляем в очередь API
            await self._api.async_send_breezer_mode(self._guid, command_data)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.error("Не удалось отправить команду на бризер %s: %s", self._guid, err)
            # Команда не ушла: показываем реальное состояние из облака
            for key in changed:
                self._pending.pop(key, None)
            self.async_write_ha_state()
            return

        # Планируем отложенный опрос сервера через 4 секунды, чтобы дать облаку обновить состояние
        await asyncio.sleep(4.0)
        _LOGGER.debug("Запуск фонового обновления состояния после команды")
        await self.coordinator.async_request_refresh()
