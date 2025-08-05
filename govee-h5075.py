#!/usr/bin/python3
import argparse
import asyncio
import json
import math
import os
import re
import struct
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta

import bleak


class MyLogger:
    LEVELS = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3}

    NAMES = ["DEBUG", "INFO", "WARN", "ERROR"]

    def __init__(self, level: int) -> None:
        self.level = level

    def error(self, s: str):
        self.log(MyLogger.LEVELS["ERROR"], s)

    def warning(self, s: str):
        self.log(MyLogger.LEVELS["WARN"], s)

    def info(self, s: str):
        self.log(MyLogger.LEVELS["INFO"], s)

    def debug(self, s: str):
        self.log(MyLogger.LEVELS["DEBUG"], s)

    def log(self, level: int, s: str):
        if level >= self.level:
            print(f"{MyLogger.NAMES[level]}\t{s}", file=sys.stderr, flush=True)

    @staticmethod
    def hexstr(bytes: bytes | bytearray) -> str:
        return " ".join([("0" + hex(b).replace("0x", ""))[-2:] for b in bytes])


LOGGER = MyLogger(level=MyLogger.LEVELS["WARN"])


class Measurement:
    def __init__(
        self,
        timestamp: datetime,
        temperature_c: float,
        rel_humidity: float,
        humidity_offset: float = 0,
        temperature_offset: float = 0,
    ) -> None:
        self.timestamp: datetime = timestamp
        self.humidity_offset: float = humidity_offset
        self.temperature_offset: float = temperature_offset
        self.temperature_c: float = temperature_c + temperature_offset
        self.rel_humidity: float = rel_humidity + humidity_offset

        z1 = (7.45 * self.temperature_c) / (235 + self.temperature_c)
        es = 6.1 * math.exp(z1 * 2.3025851)
        e = es * self.rel_humidity / 100.0
        z2 = e / 6.1

        # absolute humidity / g/m3
        self.abs_humidity: float = (
            round((216.7 * e) / (273.15 + self.temperature_c) * 10) / 10.0
        )

        z3 = 0.434292289 * math.log(z2)
        self.dew_point_c: float = int((235 * z3) / (7.45 - z3) * 10) / 10.0
        self.steam_pressure: float = int(e * 10) / 10.0

        self.temperature_f: float = Measurement.to_fahrenheit(self.temperature_c)
        self.dew_point_f: float = Measurement.to_fahrenheit(self.dew_point_c)

    @staticmethod
    def to_fahrenheit(temperature_c: float) -> float:
        return temperature_c * 9.0 / 5.0 + 32

    @staticmethod
    def from_bytes(
        bytes: bytes | bytearray,
        timestamp: datetime | None = None,
        little_endian=False,
        humidity_offset: float = 0,
        temperature_offset: float = 0,
    ) -> "Measurement":
        if not timestamp:
            timestamp = datetime.now()

        if len(bytes) == 4:
            temperature_c, rel_humidity = (
                struct.unpack("<hh", bytes)
                if little_endian
                else struct.unpack(">hh", bytes)
            )
            temperature_c /= 100
            rel_humidity /= 100

        elif len(bytes) == 3:
            raw = struct.unpack(">I", bytearray([0]) + bytes)[0]
            if raw & 0x800000:
                is_negative = True
                raw = raw ^ 0x800000
            else:
                is_negative = False

            temperature_c = int(raw / 1000) / 10.0

            if is_negative:
                temperature_c = 0 - temperature_c

            rel_humidity = (raw % 1000) / 10.0

        else:
            assert False

        return Measurement(
            timestamp=timestamp,
            temperature_c=temperature_c,
            rel_humidity=rel_humidity,
            humidity_offset=humidity_offset,
            temperature_offset=temperature_offset,
        )

    def __str__(self) -> str:
        s: "list[str]" = list()

        s.append(
            f"Timestamp:            " f"{self.timestamp.strftime('%Y-%m-%d %H:%M')}"
        )
        s.append(
            f"Temperature:          "
            f"{self.temperature_c:.1f} °C / {self.temperature_f:.1f} °F"
        )
        if self.temperature_offset:
            s.append(
                f"Temperature offset:   "
                f"{self.temperature_offset:.1f} °C / {Measurement.to_fahrenheit(self.temperature_offset):.1f} °F"
            )
        s.append(f"Rel. humidity:        {self.rel_humidity:.1f} %")

        if self.humidity_offset:
            s.append(f"Rel. humidity offset: {self.humidity_offset:.1f} %")

        s.append(
            f"Dew point:            "
            f"{self.dew_point_c:.1f} °C / {self.dew_point_f:.1f} °F"
        )
        s.append(f"Abs. humidity:        {self.abs_humidity:.1f} g/m³")
        s.append(f"Steam pressure:       {self.steam_pressure:.1f} mbar")

        return "\n".join(s)

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp.strftime("%Y-%m-%d %H:%M"),
            "temperature_c": round(self.temperature_c, 1),
            "temperature_f": round(self.temperature_f, 1),
            "temperature_offset": round(self.temperature_offset, 1),
            "rel_humidity": round(self.rel_humidity, 1),
            "humidity_offset": round(self.humidity_offset, 1),
            "abs_humidity": round(self.abs_humidity, 1),
            "dew_point_c": round(self.dew_point_c, 1),
            "dew_point_f": round(self.dew_point_f, 1),
            "steam_pressure": round(self.steam_pressure, 1),
        }


class Alarm:
    def __init__(self, active: bool, lower: float, upper: float, unit: str = ""):
        self.active: bool = active
        self.lower: float = lower
        self.upper: float = upper
        self.unit: str = unit

    @staticmethod
    def from_bytes(bytes: bytearray, unit: str) -> "Alarm":
        active, lower, upper = struct.unpack("<?hh", bytes)
        return Alarm(active=active, lower=lower / 100.0, upper=upper / 100.0, unit=unit)

    def to_bytes(self) -> bytes:
        return struct.pack(
            "<?hh", self.active, int(self.lower * 100), int(self.upper * 100)
        )

    def __str__(self):
        return "%s, lower threshold: %.1f%s, upper threshold: %.1f%s" % (
            "active" if self.active else "inactive",
            self.lower,
            self.unit,
            self.upper,
            self.unit,
        )

    def to_dict(self) -> dict:
        return {"active": self.active, "lower": self.lower, "upper": self.upper}


class DataControl:
    DATA_CONTROL_IDLE = 0
    DATA_CONTROL_WAIT = 1
    DATA_CONTROL_STARTED = 2
    DATA_CONTROL_COMPLETE = 3
    DATA_CONTROL_INCOMPLETE = -1

    def __init__(self, expected_msg: int) -> None:
        self.timestamp: datetime = datetime.now()
        self.status: int = DataControl.DATA_CONTROL_IDLE
        self.expected_msg: int = expected_msg
        self.counted_msg: int = 0
        self.received_msg: int = 0
        self.measurements: "list[Measurement]" = list()

    def count(self) -> None:
        self.counted_msg += 1


class MacAndSerial:
    def __init__(self, mac: str, serial: int):
        self.mac: str = mac
        self.serial: int = serial

    @staticmethod
    def from_bytes(bytes: bytearray) -> "MacAndSerial":
        mac = list()
        for i in range(6):
            m = "0%s" % hex(bytes[5 - i]).upper().replace("0X", "")
            mac.append(m[-2:])

        return MacAndSerial(
            mac=MacAndSerial.decode_mac(bytes=bytes),
            serial=struct.unpack("<h", bytes[6:8])[0],
        )

    @staticmethod
    def decode_mac(bytes: bytearray) -> str:
        mac = list()
        for i in range(6):
            m = "0%s" % hex(bytes[5 - i]).upper().replace("0X", "")
            mac.append(m[-2:])

        return ":".join(mac)

    def __str__(self):
        return f"{self.mac}, {self.serial}"

    def to_dict(self) -> dict:
        return {"mac": self.mac, "serial": self.serial}


class GoveeThermometerHygrometer(bleak.BleakClient):
    MAC_PREFIX = "A4:C1:38:"

    UUID_NAME = "00002a00-0000-1000-8000-00805f9b34fb"
    UUID_DEVICE = "494e5445-4c4c-495f-524f-434b535f2011"
    UUID_COMMAND = "494e5445-4c4c-495f-524f-434b535f2012"
    UUID_DATA = "494e5445-4c4c-495f-524f-434b535f2013"

    REQUEST_CURRENT_MEASUREMENT = bytearray([0xAA, 0x01])
    REQUEST_CURRENT_MEASUREMENT2 = bytearray([0xAA, 0x0A])

    REQUEST_ALARM_HUMIDTY = bytearray([0xAA, 0x03])
    REQUEST_ALARM_TEMPERATURE = bytearray([0xAA, 0x04])
    REQUEST_OFFSET_HUMIDTY = bytearray([0xAA, 0x06])
    REQUEST_OFFSET_TEMPERATURE = bytearray([0xAA, 0x07])
    REQUEST_BATTERY_LEVEL = bytearray([0xAA, 0x08])
    REQUEST_MAC_AND_SERIAL = bytearray([0xAA, 0x0C])
    REQUEST_HARDWARE = bytearray([0xAA, 0x0D])
    REQUEST_FIRMWARE = bytearray([0xAA, 0x0E])
    REQUEST_MAC_ADDRESS = bytearray([0xAA, 0x0F])

    SEND_RECORDS_TX_REQUEST = bytearray([0x33, 0x01])
    SEND_ALARM_HUMIDTY = bytearray([0x33, 0x03])
    SEND_ALARM_TEMPERATURE = bytearray([0x33, 0x04])
    SEND_OFFSET_HUMIDTY = bytearray([0x33, 0x06])
    SEND_OFFSET_TEMPERATURE = bytearray([0x33, 0x07])

    RECORDS_TX_COMPLETED = bytearray([0xEE, 0x01])

    def __init__(self, address) -> None:
        super().__init__(address, timeout=30.0)

        self.name: str | None = None
        self.manufacturer: str | None = None
        self.model: str | None = None
        self.hardware: str | None = None
        self.firmware: str | None = None
        self.mac_and_serial: MacAndSerial | None = None
        self.mac: str | None = None
        self.battery_level: int | None = None

        self.humidity_alarm: Alarm | None = None
        self.temperature_alarm: Alarm | None = None
        self.humidity_offset: float = 0
        self.temperature_offset: float = 0
        self.measurement: Measurement | None = None

        self._data_control: DataControl | None = None

    async def connect(self, **kwargs) -> bool:
        async def notification_handler_device(
            characteristic: bleak.BleakGATTCharacteristic, bytes: bytearray
        ) -> None:
            LOGGER.debug(
                f"{self.address}: <<< received notification with device data("
                f"{MyLogger.hexstr(bytes)})"
            )

            if bytes[0:2] == GoveeThermometerHygrometer.REQUEST_ALARM_HUMIDTY:
                self.humidity_alarm = Alarm.from_bytes(bytes[2:7], " %")
                LOGGER.info(
                    f"{self.address}: received configuration for humidity alarm: "
                    f"{str(self.humidity_alarm)}"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_ALARM_TEMPERATURE:
                self.temperature_alarm = Alarm.from_bytes(bytes[2:7], " °C")
                LOGGER.info(
                    f"{self.address}: received configuration for temperature alarm: "
                    f"{str(self.temperature_alarm)}"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_OFFSET_HUMIDTY:
                self.humidity_offset = struct.unpack("<h", bytes[2:4])[0] / 100.0
                LOGGER.info(
                    f"{self.address}: received configuration for humidity offset: "
                    f"{self.humidity_offset:.1f} %"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_OFFSET_TEMPERATURE:
                self.temperature_offset = struct.unpack("<h", bytes[2:4])[0] / 100.0
                LOGGER.info(
                    f"{self.address}: received configuration for temperature offset: "
                    f"{self.temperature_offset:.1f} °C"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_BATTERY_LEVEL:
                self.battery_level = bytes[2]
                LOGGER.info(
                    f"{self.address}: received battery level: "
                    f"{self.battery_level} %"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_CURRENT_MEASUREMENT2:
                self.measurement = Measurement.from_bytes(
                    bytes=bytes[2:6],
                    little_endian=True,
                    humidity_offset=self.humidity_offset or 0,
                    temperature_offset=self.temperature_offset or 0,
                )
                LOGGER.info(
                    f"{self.address}: received current measurement:\n"
                    f"{str(self.measurement)}"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_MAC_AND_SERIAL:
                self.mac_and_serial = MacAndSerial.from_bytes(bytes[2:10])
                LOGGER.info(
                    f"{self.address}: received mac address and serial: "
                    f"{str(self.mac_and_serial)}"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_HARDWARE:
                self.hardware = bytes[2:9].decode()
                LOGGER.info(
                    f"{self.address}: received hardware version: " f"{self.hardware}"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_FIRMWARE:
                self.firmware = bytes[2:9].decode()
                LOGGER.info(
                    f"{self.address}: received firmware version: " f"{self.firmware}"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.REQUEST_MAC_ADDRESS:
                self.mac = MacAndSerial.decode_mac(bytes[2:8])
                LOGGER.info(
                    f"{self.address}: received mac address: " f"{str(self.mac)}"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.SEND_ALARM_HUMIDTY:
                LOGGER.info(
                    f"{self.address}: configuration for humidity alarm successful"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.SEND_ALARM_TEMPERATURE:
                LOGGER.info(
                    f"{self.address}: configuration for temperature alarm successful"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.SEND_OFFSET_HUMIDTY:
                LOGGER.info(
                    f"{self.address}: configuration for humidity offset successful"
                )

            elif bytes[0:2] == GoveeThermometerHygrometer.SEND_OFFSET_TEMPERATURE:
                LOGGER.info(
                    f"{self.address}: configuration for temperature offset successful"
                )

        async def notification_handler_data(
            characteristic: bleak.BleakGATTCharacteristic, bytes: bytearray
        ) -> None:
            LOGGER.debug(
                f"{self.address}: <<< received notification with measurement data ("
                f"{MyLogger.hexstr(bytes)})"
            )

            if not self._data_control:
                return

            for i in range(6):
                minutes_back = struct.unpack(">H", bytes[0:2])[0]
                if bytes[2 + 3 * i] == 0xFF:
                    continue

                timestamp = self._data_control.timestamp - timedelta(
                    minutes=minutes_back - i
                )
                _ba = bytearray(bytes[2 + 3 * i : 5 + 3 * i])
                measurement = Measurement.from_bytes(
                    bytes=_ba,
                    timestamp=timestamp,
                    humidity_offset=self.humidity_offset,
                    temperature_offset=self.temperature_offset,
                )
                LOGGER.debug(
                    f"{self.address}: Decoded measurement data("
                    f"{MyLogger.hexstr(_ba)}) is temperature={measurement.temperature_c} °C, humidity={measurement.rel_humidity} %"
                )
                self._data_control.measurements.append(measurement)

            self._data_control.count()

        async def notification_handler_command(
            characteristic: bleak.BleakGATTCharacteristic, bytes: bytearray
        ) -> None:
            LOGGER.debug(
                f"{self.address}: <<< received notification after command ("
                f"{MyLogger.hexstr(bytes)})"
            )

            if bytes[0:2] == GoveeThermometerHygrometer.REQUEST_CURRENT_MEASUREMENT:
                self.measurement = Measurement.from_bytes(
                    bytes=bytes[2:6],
                    little_endian=False,
                    humidity_offset=self.humidity_offset or 0,
                    temperature_offset=self.temperature_offset or 0,
                )
                self.battery_level = bytes[6]
                LOGGER.info(
                    f"{self.address}: received current measurement and battery level:\n"
                    f"{str(self.measurement)}\n_battery level:        {self.battery_level} %"
                )

            elif (
                bytes[0:2] == GoveeThermometerHygrometer.SEND_RECORDS_TX_REQUEST
                and self._data_control
            ):
                LOGGER.info(f"{self.address}: Data transmission starts")
                self._data_control.status = DataControl.DATA_CONTROL_STARTED

            elif (
                bytes[0:2] == GoveeThermometerHygrometer.RECORDS_TX_COMPLETED
                and self._data_control
            ):
                self._data_control.received_msg = struct.unpack(">H", bytes[2:4])[0]
                if self._data_control.received_msg == self._data_control.counted_msg:
                    LOGGER.info(f"{self.address}: Data transmission completed")
                    self._data_control.status = DataControl.DATA_CONTROL_COMPLETE
                else:
                    LOGGER.info(f"{self.address}: Data transmission aborted")
                    self._data_control.status = DataControl.DATA_CONTROL_INCOMPLETE

        LOGGER.info(f"{self.address}: Request to connect")
        await super().connect()

        if self.is_connected:
            LOGGER.info(f"{self.address}: Successfully connected")
            LOGGER.debug(
                f"{self.address}: Start listening for notifications for device data on UUID "
                f"{self.UUID_DEVICE}"
            )
            await self.start_notify(
                self.UUID_DEVICE, callback=notification_handler_device
            )
            LOGGER.debug(
                f"{self.address}: Start listening for notifications for commands on UUID "
                f"{self.UUID_COMMAND}"
            )
            await self.start_notify(
                self.UUID_COMMAND, callback=notification_handler_command
            )
            LOGGER.debug(
                f"{self.address}: Start listening for notifications for data on UUID "
                f"{self.UUID_DATA}"
            )
            await self.start_notify(self.UUID_DATA, callback=notification_handler_data)
            await asyncio.sleep(0.2)
        else:
            LOGGER.error(f"{self.address}: Connecting has failed")

        return True

    async def disconnect(self) -> bool:
        LOGGER.info(f"{self.address}: Request to disconnect")
        if self.is_connected:
            await super().disconnect()
            LOGGER.info(f"{self.address}: Successfully disconnected")

        return True

    async def write_gatt_char_command(
        self, uuid: str, command: bytearray, params: Sequence[int] | None = None
    ) -> None:
        if not uuid or not command:
            return

        _bytearray = bytearray(command)
        if params:
            _bytearray.extend(params)

        if len(_bytearray) < 20:
            _bytearray.extend([0] * (19 - len(_bytearray)))
            _checksum = 0
            for _b in _bytearray:
                _checksum ^= _b

            _bytearray.append(_checksum)

        LOGGER.debug(
            "%s: >>> write_gatt_char(%s, %s)"
            % (self.address, uuid, MyLogger.hexstr(_bytearray))
        )

        await self.write_gatt_char(uuid, _bytearray, response=True)

    async def read_gatt_char_as_str(self, uuid: str) -> str | None:
        if not uuid:
            return

        LOGGER.debug(
            f"{self.address}: >>> read_gatt_char("
            f"{GoveeThermometerHygrometer.UUID_NAME})"
        )
        bytes = await super().read_gatt_char(GoveeThermometerHygrometer.UUID_NAME)

        if not bytes:
            LOGGER.debug(f"{self.address}: <<< no response data received")
            return
        else:
            LOGGER.debug(f"{self.address}: <<< response data({MyLogger.hexstr(bytes)})")
            return bytes.decode().replace("\u0000", "")

    async def request_recorded_data(self, start: int, end: int) -> "list[Measurement]":
        LOGGER.info(
            f"{self.address}: request recorded measurements from "
            f"{start} to {end} minutes in the past"
        )

        self._data_control = DataControl(expected_msg=math.ceil((start - end + 1) / 6))
        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_COMMAND,
            command=GoveeThermometerHygrometer.SEND_RECORDS_TX_REQUEST,
            params=[start >> 8, start & 0xFF, end >> 8, end & 0xFF],
        )

        i = 0
        while i < 600 and (
            self._data_control.status
            not in [
                DataControl.DATA_CONTROL_COMPLETE,
                DataControl.DATA_CONTROL_INCOMPLETE,
            ]
        ):
            await asyncio.sleep(0.1)
            i += 1

        measurements = self._data_control.measurements
        self._data_control = None
        return measurements

    async def request_device_name(self) -> str:
        LOGGER.info(f"{self.address}: request device name")

        name = await self.read_gatt_char_as_str(
            uuid=GoveeThermometerHygrometer.UUID_NAME
        )
        assert name is not None
        LOGGER.info(f"{self.address}: received device name: {name}")

        self.name = name
        self.manufacturer = name[0:2]
        self.model = name[2:7]
        return name

    async def request_humidity_alarm(self) -> None:
        LOGGER.info(f"{self.address}: request configuration for humidity alarm")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_ALARM_HUMIDTY,
        )

    async def request_temperature_alarm(self) -> None:
        LOGGER.info(f"{self.address}: request configuration for temperature alarm")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_ALARM_TEMPERATURE,
        )

    async def request_humidity_offset(self) -> None:
        LOGGER.info(f"{self.address}: request configuration for humidity offset")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_OFFSET_HUMIDTY,
        )

    async def request_temperature_offset(self) -> None:
        LOGGER.info(f"{self.address}: request configuration for temperature offset")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_OFFSET_TEMPERATURE,
        )

    async def request_battery_level(self) -> None:
        LOGGER.info(f"{self.address}: request battery level")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_BATTERY_LEVEL,
        )

    async def request_mac_address(self) -> None:
        LOGGER.info(f"{self.address}: request MAC address")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_MAC_ADDRESS,
        )

    async def request_mac_and_serial(self) -> None:
        LOGGER.info(f"{self.address}: request MAC address and serial no.")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_MAC_AND_SERIAL,
        )

    async def request_hardware_version(self) -> None:
        LOGGER.info(f"{self.address}: request hardware version")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_HARDWARE,
        )

    async def request_firmware_version(self) -> None:
        LOGGER.info(f"{self.address}: request firmware version")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_FIRMWARE,
        )

    async def request_measurement(self) -> None:
        LOGGER.info(f"{self.address}: request current measurement")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.REQUEST_CURRENT_MEASUREMENT2,
        )

    async def request_measurement_and_battery(self) -> None:
        LOGGER.info(f"{self.address}: request current measurement and battery")

        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_COMMAND,
            command=GoveeThermometerHygrometer.REQUEST_CURRENT_MEASUREMENT,
        )

    async def set_humidity_alarm(self, alarm: Alarm) -> None:
        LOGGER.info(f"{self.address}: set humidity alarm: {str(alarm)}")

        if (
            alarm.active is None
            or alarm.lower < 0.0
            or alarm.lower > 99.9
            or alarm.upper < 0.1
            or alarm.upper > 100
        ):
            LOGGER.error("Values for humidity alarm are invalid.")
            return

        bytes = alarm.to_bytes()
        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.SEND_ALARM_HUMIDTY,
            params=bytes,
        )

    async def set_temperature_alarm(self, alarm: Alarm) -> None:
        LOGGER.info(f"{self.address}: set temperature alarm: {str(alarm)}")

        if (
            alarm.active is None
            or alarm.lower < -20.0
            or alarm.lower > 59.9
            or alarm.upper < -19.9
            or alarm.upper > 60.0
        ):
            LOGGER.error("Values for temperature alarm are invalid.")
            return

        bytes = alarm.to_bytes()
        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.SEND_ALARM_TEMPERATURE,
            params=bytes,
        )

    async def set_humidity_offset(self, offset: float) -> None:
        LOGGER.info(f"{self.address}: set humidity offset: {offset:.1f} %")

        if offset is None or offset < -20.0 or offset > 20.0:
            LOGGER.error(
                "Value for humidity offset is invalid. Must be between -20.0 and 20.0"
            )
            return

        bytes = struct.pack("<h", int(offset * 100))
        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.SEND_OFFSET_HUMIDTY,
            params=bytes,
        )

    async def set_temperature_offset(self, offset: float) -> None:
        LOGGER.info(f"{self.address}: set temperature offset: {offset:.1f} °C")

        if offset is None or offset < -3.0 or offset > 3.0:
            LOGGER.error(
                "Value for temperature offset is invalid. Must be between -3.0 and 3.0"
            )
            return

        bytes = struct.pack("<h", int(offset * 100))
        await self.write_gatt_char_command(
            uuid=GoveeThermometerHygrometer.UUID_DEVICE,
            command=GoveeThermometerHygrometer.SEND_OFFSET_TEMPERATURE,
            params=bytes,
        )

    @staticmethod
    async def scan(consumer, duration: int = 20, unique: bool = True, progress=None):
        found_devices = list()

        def callback(
            device: bleak.BLEDevice, advertising_data: bleak.AdvertisementData
        ):
            if unique is False or device.address not in found_devices:
                found_devices.append(device.address)
                if device.name and device.address.upper().startswith(
                    GoveeThermometerHygrometer.MAC_PREFIX
                ):
                    if 0xEC88 in advertising_data.manufacturer_data:
                        LOGGER.debug(
                            f"{device.address} ({device.name}): Received advertisement data({MyLogger.hexstr(advertising_data.manufacturer_data[0xec88])})"
                        )

                        if device.address in alias.aliases:
                            humidity_offset = (
                                alias.aliases[device.address][1]
                                if alias.aliases[device.address][1]
                                else 0.0
                            )
                            temperature_offset = (
                                alias.aliases[device.address][2]
                                if alias.aliases[device.address][2]
                                else 0.0
                            )
                        else:
                            humidity_offset = 0.0
                            temperature_offset = 0.0

                        measurement = Measurement.from_bytes(
                            bytes=advertising_data.manufacturer_data[0xEC88][1:4],
                            humidity_offset=humidity_offset,
                            temperature_offset=temperature_offset,
                        )

                        LOGGER.debug(
                            f"{device.address}: Decoded measurement data("
                            f"{MyLogger.hexstr(advertising_data.manufacturer_data[0xec88][0:4])}) is temperature={measurement.temperature_c}°C, humidity={measurement.rel_humidity}%"
                        )
                        battery = advertising_data.manufacturer_data[0xEC88][4]
                        LOGGER.debug(
                            f"{device.address}: Decoded battery data("
                            f"{hex(advertising_data.manufacturer_data[0xec88][4])}) is {battery}%"
                        )

                        consumer(device.address, device.name, battery, measurement)

                elif device.name and progress:
                    progress(len(found_devices))

        async with bleak.BleakScanner(callback):
            if duration:
                await asyncio.sleep(duration)
            else:
                while True:
                    await asyncio.sleep(1)

    def __str__(self) -> str:
        s: "list[str]" = list()

        if self.name:
            s.append(f"Devicename:           {self.name}")

        s.append(f"Address:              {self.address}")

        if self.manufacturer:
            s.append(f"Manufacturer:         {self.manufacturer}")

        if self.model:
            s.append(f"Model:                {self.model}")

        if self.hardware:
            s.append(f"Hardware-Rev.:        {self.hardware}")

        if self.firmware:
            s.append(f"Firmware-Rev.:        {self.firmware}")

        if self.battery_level:
            s.append(f"Battery level:        {self.battery_level} %")

        if self.humidity_alarm:
            s.append(f"Humidity alarm:       {str(self.humidity_alarm)}")

        if self.temperature_alarm:
            s.append(f"Temperature alarm:    {str(self.temperature_alarm)}")

        if self.humidity_offset:
            s.append(f"Humidity offset:      {self.humidity_offset:.1f} %")

        if self.temperature_offset:
            s.append(f"Temperature offset:   {self.temperature_offset:.1f} °C")

        if self.measurement:
            s.append(f"\n{str(self.measurement)}")

        return "\n".join(s)

    def to_dict(self) -> dict:
        return {
            "name": self.name.strip() if self.name else None,
            "address": self.address,
            "manufacturer": self.manufacturer,
            "model": self.model,
            "hardware": self.hardware,
            "firmware": self.firmware,
            "battery": self.battery_level,
            "humidity_alarm": (
                self.humidity_alarm.to_dict() if self.humidity_alarm else None
            ),
            "temperature_alarm": (
                self.temperature_alarm.to_dict() if self.temperature_alarm else None
            ),
            "humidity_offset": self.humidity_offset,
            "temperature_offset": self.temperature_offset,
            "current_measurement": (
                self.measurement.to_dict() if self.measurement else None
            ),
        }


class Alias:
    _KNOWN_DEVICES_FILE = ".known_govees"

    def __init__(self) -> None:
        self.aliases: "dict[str,tuple[str, float, float]]" = dict()
        try:
            filename = os.path.join(
                (
                    os.environ["USERPROFILE"]
                    if os.name == "nt"
                    else os.environ["HOME"] if "HOME" in os.environ else "~"
                ),
                Alias._KNOWN_DEVICES_FILE,
            )

            if os.path.isfile(filename):
                with open(filename, "r") as ins:
                    for line in ins:
                        _m = re.match(
                            r"([0-9A-Fa-f:]+) +([^ ]+)( (-?\d+\.\d) (-?\d+\.\d))?$",
                            line,
                        )
                        if _m and _m.groups()[0].upper().startswith(
                            GoveeThermometerHygrometer.MAC_PREFIX
                        ):
                            alias = _m.groups()[1].strip()
                            humidity_offset = (
                                float(_m.groups()[3]) if _m.groups()[3] else 0.0
                            )
                            temperature_offset = (
                                float(_m.groups()[4]) if _m.groups()[4] else 0.0
                            )

                            self.aliases[_m.groups()[0]] = (
                                alias,
                                humidity_offset,
                                temperature_offset,
                            )

        except:
            pass

    def resolve(self, label: str) -> str | None:
        if label.upper().startswith(GoveeThermometerHygrometer.MAC_PREFIX):
            return label
        else:
            macs = [a for a in self.aliases if self.aliases[a][0].startswith(label)]
            return macs[0] if macs else None


def arg_parse(args: "list[str]") -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="govee-h5075.py",
        description="Shell script in order to request Govee H5075 temperature humidity sensor",
    )

    parser.add_argument("-a", "--address", help="MAC address or alias")
    parser.add_argument(
        "-s", "--scan", help="scan for devices for 20 seconds", action="store_true"
    )
    parser.add_argument(
        "-m",
        "--measure",
        help="capture measurements/advertisements from nearby devices",
        action="store_true",
    )
    parser.add_argument(
        "--status",
        help="request current temperature, humidity and battery level for given MAC address or alias",
        action="store_true",
    )
    parser.add_argument(
        "-i",
        "--info",
        help="request device information and configuration for given MAC address or alias",
        action="store_true",
    )
    parser.add_argument(
        "--set-humidity-alarm",
        metavar='"<on|off> <lower> <upper>"',
        help='set temperature alarm. Range is from 0.0 to 100.0 in steps of 0.1, e.g. "on 30.0 75.0"',
        type=str,
    )
    parser.add_argument(
        "--set-temperature-alarm",
        metavar='"<on|off> <lower> <upper>"',
        help='set temperature alarm. Range is from -20.0 to 60.0 in steps of 0.1, e.g. "on 15.0 26.0"',
        type=str,
    )
    parser.add_argument(
        "--set-humidity-offset",
        metavar="<offset>",
        help="set offset for humidity to calibrate. Range is from -20.0 to 20.0 in steps of 0.1, e.g. -5.0",
        type=float,
    )
    parser.add_argument(
        "--set-temperature-offset",
        metavar="<offset>",
        help="set offset for temperature to calibrate. Range is from -3.0 to 3.0 in steps of 0.1, e.g. -1.0",
        type=float,
    )
    parser.add_argument(
        "-d",
        "--data",
        help="request recorded data for given MAC address or alias",
        action="store_true",
    )
    parser.add_argument(
        "--start",
        metavar="<hhh:mm>",
        help="request recorded data from start time expression, e.g. 480:00 (here max. value 20 days)",
        type=str,
        default=None,
    )
    parser.add_argument(
        "--end",
        metavar="<hhh:mm>",
        help="request recorded data to end time expression, e.g. 480:00 (here max. value 20 days)",
        type=str,
        default=None,
    )
    parser.add_argument(
        "-j", "--json", help="print in JSON format", action="store_true"
    )
    parser.add_argument(
        "-l", "--log", help="print logging information", choices=MyLogger.NAMES
    )

    return parser.parse_args(args)


def scan():
    def stdout_consumer(
        address: str, name: str, battery: int, measurement: Measurement
    ) -> None:
        label = (
            alias.aliases[address][0] if address in alias.aliases else address
        ) + " " * 21
        print(
            f"{label[:21]} {name}  {measurement.temperature_c:.1f}°C       {measurement.dew_point_c:.1f}°C     {measurement.temperature_f:.1f}°F       {measurement.dew_point_f:.1f}°F     {measurement.rel_humidity:.1f}%          {measurement.abs_humidity:.1f} g/m³      {measurement.steam_pressure:.1f} mbar       {battery}%",
            flush=True,
        )

    def progress(found: int) -> None:
        print(" %i bluetooth devices seen" % found, end="\r", file=sys.stderr)

    print(
        "MAC-Address/Alias     Device name   Temperature  Dew point  Temperature  Dew point  Rel. humidity  Abs. humidity  Steam pressure  Battery",
        flush=True,
    )
    asyncio.run(
        GoveeThermometerHygrometer.scan(consumer=stdout_consumer, progress=progress)
    )


def measure():
    def stdout_consumer(
        address: str, name: str, battery: int, measurement: Measurement
    ) -> None:
        timestamp = measurement.timestamp.strftime("%Y-%m-%d %H:%M:%S")
        label = (
            alias.aliases[address][0] if address in alias.aliases else address
        ) + " " * 21

        print(
            f"{timestamp}   {label[:21]} {name}  {measurement.temperature_c:.1f}°C       {measurement.dew_point_c:.1f}°C     {measurement.temperature_f:.1f}°F       {measurement.dew_point_f:.1f}°F     {measurement.rel_humidity:.1f}%          {measurement.abs_humidity:.1f} g/m³      {measurement.steam_pressure:.1f} mbar       {battery}%",
            flush=True,
        )

    print(
        "Timestamp             MAC-Address/Alias     Device name   Temperature  Dew point  Temperature  Dew point  Rel. humidity  Abs. humidity  Steam pressure  Battery",
        flush=True,
    )
    asyncio.run(
        GoveeThermometerHygrometer.scan(
            unique=False, duration=0, consumer=stdout_consumer
        )
    )


async def status(label: str, _json: bool = False) -> None:
    mac = alias.resolve(label=label)
    if not mac:
        LOGGER.error(
            f"Unable to resolve alias or mac " f"{label}. Pls. check ~/.known_govees"
        )
        return

    device = None
    try:
        device = GoveeThermometerHygrometer(mac)
        await device.connect()
        await device.request_humidity_offset()
        await device.request_temperature_offset()
        await device.request_measurement()

        await asyncio.sleep(0.3)
        if _json:
            assert device.measurement is not None
            print(json.dumps(device.measurement.to_dict(), indent=2))
        else:
            print(device.measurement)

    except Exception as e:
        LOGGER.error(f"{mac}: {str(e)}")

    finally:
        if device is not None:
            await device.disconnect()


async def device_info(label: str, _json: bool = False) -> None:
    mac, device = None, None
    try:
        mac = alias.resolve(label=label)
        device = GoveeThermometerHygrometer(mac)
        await device.connect()
        await device.request_device_name()
        await device.request_humidity_alarm()
        await device.request_temperature_alarm()
        await device.request_humidity_offset()
        await device.request_temperature_offset()
        await device.request_hardware_version()
        await device.request_firmware_version()
        await device.request_measurement_and_battery()

        await asyncio.sleep(0.5)
        if _json:
            print(json.dumps(device.to_dict(), indent=2))
        else:
            print(device)

    except Exception as e:
        LOGGER.error(f"{mac}: {str(e)}")

    finally:
        if device is not None:
            await device.disconnect()


async def configure_device(
    label: str,
    humidity_alarm: str | None = None,
    temperature_alarm: str | None = None,
    humidity_offset: float | None = None,
    temperature_offset: float | None = None,
) -> None:
    def parse_alarm(arg: str, unit: str) -> Alarm | None:
        if not arg:
            return

        m = re.match(r"^(on|off) (-?\d{1,2}\.\d) (-?\d{1,3}\.\d)$", arg.lower())
        if not m:
            return

        return Alarm(
            active="on" == m.groups()[0],
            lower=float(m.groups()[1]),
            upper=float(m.groups()[2]),
            unit=unit,
        )

    has_errors = False
    if humidity_alarm is not None:
        humidity_alarm: Alarm | None = parse_alarm(arg=humidity_alarm, unit=" %")
        if not (
            humidity_alarm is not None
            and 0 <= humidity_alarm.lower <= 99.9
            and 0.1 <= humidity_alarm.upper <= 100
        ):
            LOGGER.error("Parameters for humidity alarm are incorrect.")
            has_errors = True

    if temperature_alarm is not None:
        temperature_alarm: Alarm | None = parse_alarm(arg=temperature_alarm, unit=" °C")
        if not (
            temperature_alarm is not None
            and -20.0 <= temperature_alarm.lower <= 59.9
            and -19.9 <= temperature_alarm.upper <= 60
        ):
            LOGGER.error("Parameters for temperature alarm are incorrect.")
            has_errors = True

    if humidity_offset:
        if humidity_offset < -20.0 or humidity_offset > 20.0:
            LOGGER.error("Parameter for humidity offset is incorrect.")
            return

    if temperature_offset:
        if temperature_offset < -3.0 or temperature_offset > 3.0:
            LOGGER.error("Parameter for temperature offset is incorrect.")
            has_errors = True

    if has_errors:
        return

    mac, device = None, None
    try:
        mac = alias.resolve(label=label)
        device = GoveeThermometerHygrometer(mac)
        await device.connect()

        if humidity_alarm is not None:
            await device.set_humidity_alarm(alarm=humidity_alarm)

        if temperature_alarm is not None:
            await device.set_temperature_alarm(alarm=temperature_alarm)

        if humidity_offset is not None:
            await device.set_humidity_offset(offset=humidity_offset)

        if temperature_offset is not None:
            await device.set_temperature_offset(offset=temperature_offset)

        await asyncio.sleep(0.5)

    except Exception as e:
        LOGGER.error(f"{mac}: {str(type(e))} {str(e)}")

    finally:
        if device is not None:
            await device.disconnect()


async def recorded_data(label: str, start: str, end: str, _json: bool = False):
    def parse_time_str(s: str) -> int:
        a = s.split(":")
        return (int(a[0]) * 60 + int(a[1])) if len(a) == 2 else int(a[0])

    device = None
    try:
        mac = alias.resolve(label=label)
        device = GoveeThermometerHygrometer(mac)
        await device.connect()
        _start = min(parse_time_str(start) if start else 60, 28800)
        _end = min(parse_time_str(end) if end else 0, 28800)
        await device.request_humidity_offset()
        await device.request_temperature_offset()
        measurements = await device.request_recorded_data(
            start=_start if _start > _end else _end,
            end=_end if _end < _start else _start,
        )
        if _json:
            print(json.dumps([m.to_dict() for m in measurements], indent=2))
        else:
            print(
                "Timestamp         Temperature  Dew point  Temperature  Dew point  Rel. humidity  Abs. humidity  Steam pressure",
                flush=True,
            )
            for m in measurements:
                timestamp = m.timestamp.strftime("%Y-%m-%d %H:%M")
                print(
                    f"{timestamp}  {m.temperature_c:.1f}°C       {m.dew_point_c:.1f}°C     {m.temperature_f:.1f}°F       "
                    f"{m.dew_point_f:.1f}°F     {m.rel_humidity:.1f}%          {m.abs_humidity:.1f} g/m³      {m.steam_pressure:.1f} mbar",
                    flush=True,
                )

    except Exception as e:
        LOGGER.error(f"An exception has occured: {str(e)}")

    finally:
        if device is not None:
            await device.disconnect()


if __name__ == "__main__":
    alias = Alias()
    try:
        if len(sys.argv) == 1:
            scan()

        else:
            args = arg_parse(sys.argv[1:])

            if args.log:
                LOGGER.level = MyLogger.NAMES.index(args.log)

            if args.scan:
                scan()

            elif args.measure:
                measure()

            elif not args.address and (
                args.status
                or args.info
                or args.data
                or args.set_humidity_alarm
                or args.set_temperature_alarm
                or args.set_humidity_offset
                or args.set_temperature_offset
            ):
                print(
                    "This operation requires to pass MAC address or alias",
                    file=sys.stderr,
                    flush=True,
                )

            elif (
                args.set_humidity_alarm
                or args.set_temperature_alarm
                or args.set_humidity_offset
                or args.set_temperature_offset
            ):
                asyncio.run(
                    configure_device(
                        label=args.address,
                        humidity_alarm=args.set_humidity_alarm,
                        temperature_alarm=args.set_temperature_alarm,
                        humidity_offset=args.set_humidity_offset,
                        temperature_offset=args.set_temperature_offset,
                    )
                )

            elif args.status:
                asyncio.run(status(label=args.address, _json=args.json))

            elif args.data:
                asyncio.run(
                    recorded_data(
                        label=args.address,
                        start=args.start,
                        end=args.end,
                        _json=args.json,
                    )
                )

            else:
                asyncio.run(device_info(label=args.address, _json=args.json))

    except KeyboardInterrupt:
        pass

    exit(0)
