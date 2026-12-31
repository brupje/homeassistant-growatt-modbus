"""Regression tests for device detection (API/detection.py)."""

import asyncio

import pytest

pytest.importorskip("pymodbus", reason="detection.py imports the transport layer")

from growatt_api.client import GrowattModbusBase
from growatt_api.const import DeviceTypes
from growatt_api.detection import default_device_type, get_device_info


class _StubDevice:
    """Records which holding-register set detection asked for."""

    def __init__(self, device_code=0):
        self.requested = None
        self.device_code = device_code

    async def read_holding_registers(self, start_index, length, unit):
        assert (start_index, length) == (43, 1)
        return {43: self.device_code}

    async def get_device_info(self, registers, max_length, unit):
        self.requested = registers
        return f"info:{len(registers)}"


def test_fixed_inverter_315_does_not_raise():
    # Previously crashed with AttributeError on DeviceTypes.OFFGRID_SPF when the
    # v3.15 inverter type was selected in the config flow.
    device = _StubDevice()
    result = asyncio.run(get_device_info(device, 1, DeviceTypes.INVERTER_315))
    assert result is not None
    assert device.requested is not None


@pytest.mark.parametrize(
    "device_type",
    [DeviceTypes.INVERTER_120, DeviceTypes.HYBRID_120, DeviceTypes.STORAGE_120],
)
def test_fixed_120_family_uses_120_registers(device_type):
    device = _StubDevice()
    result = asyncio.run(get_device_info(device, 1, device_type))
    assert result is not None


def test_fixed_legacy_inverter_uses_315_registers():
    # The legacy "inverter" type polls the v3.15 map (see device._REGISTER_SETS);
    # returning None here made such entries impossible to reconfigure.
    from growatt_api.device_type.inverter_315 import HOLDING_REGISTERS_315

    device = _StubDevice()
    assert asyncio.run(get_device_info(device, 1, DeviceTypes.INVERTER)) is not None
    assert device.requested is HOLDING_REGISTERS_315


from growatt_api.device_type.base import GrowattDeviceInfo  # noqa: E402
from growatt_api.device_type.inverter_120 import HOLDING_REGISTERS_120  # noqa: E402


def _info(version):
    return GrowattDeviceInfo(
        serial_number="S",
        model="M",
        firmware="F",
        mppt_trackers=1,
        grid_phases=1,
        modbus_version=version,
        device_type="t",
    )


class _VersionDevice:
    """Returns a different modbus_version per holding-register set probed."""

    def __init__(self, v120, v315):
        self.v120, self.v315 = v120, v315

    async def read_holding_registers(self, start_index, length, unit):
        return {start_index: 0}

    async def get_device_info(self, registers, max_length, unit):
        return _info(self.v120 if registers is HOLDING_REGISTERS_120 else self.v315)


def test_autodetect_selects_v120():
    result = asyncio.run(get_device_info(_VersionDevice(1.24, 0.0), 1))
    assert result.modbus_version == 1.24


def test_autodetect_selects_v315():
    result = asyncio.run(get_device_info(_VersionDevice(0.0, 3.05), 1))
    assert result.modbus_version == 3.05


def test_autodetect_unknown_version_returns_none():
    assert asyncio.run(get_device_info(_VersionDevice(0.0, 0.0), 1)) is None


def test_autodetect_accepts_exactly_v315():
    result = asyncio.run(get_device_info(_VersionDevice(0.0, 3.15), 1))
    assert result is not None and result.modbus_version == 3.15


def test_autodetect_tries_v315_when_v120_probe_is_rejected():
    """A v3.15 inverter may reject the v1.24 identity addresses outright.

    That exception used to abort detection before the v3.15 layout was tried.
    """
    from growatt_api.exception import ModbusException

    class _Rejects120(_VersionDevice):
        async def get_device_info(self, registers, max_length, unit):
            if registers is HOLDING_REGISTERS_120:
                raise ModbusException("illegal data address")
            return await super().get_device_info(registers, max_length, unit)

    result = asyncio.run(get_device_info(_Rejects120(0.0, 3.05), 1))
    assert result is not None and result.modbus_version == 3.05


@pytest.mark.parametrize(
    ("version", "expected"),
    [(1.24, DeviceTypes.INVERTER_120), (3.05, DeviceTypes.INVERTER_315)],
)
def test_default_device_type_is_a_selectable_type(version, expected):
    assert default_device_type(_info(version)) is expected


@pytest.mark.parametrize(
    "device_type", [DeviceTypes.HYBRID_120, DeviceTypes.STORAGE_120]
)
def test_storage_types_read_the_serial_from_3001(device_type):
    """Holding 23 is empty on storage/hybrid devices; the serial is at 3001.

    Verified on a MOD TL3-XH: 23-27 read zeros, 3001+ read "HHM0DAA03B".
    Reading 23 gave these entries an empty serial as their unique_id.
    """
    from growatt_api.device_type.attrs import ATTR_SERIAL_NUMBER

    device = _StubDevice()
    asyncio.run(get_device_info(device, 1, device_type))

    serial = [r for r in device.requested if r.name == ATTR_SERIAL_NUMBER]
    assert [(r.register, r.length) for r in serial] == [(3001, 15)]


def test_plain_v124_inverter_still_reads_the_serial_from_23():
    from growatt_api.device_type.attrs import ATTR_SERIAL_NUMBER

    device = _StubDevice()
    asyncio.run(get_device_info(device, 1, DeviceTypes.INVERTER_120))

    serial = [r for r in device.requested if r.name == ATTR_SERIAL_NUMBER]
    assert [r.register for r in serial] == [23]


class _RegisterDevice(GrowattModbusBase):
    """The real identity decoding on top of canned holding registers."""

    def __init__(self, registers):
        self.registers = registers

    async def read_holding_registers(self, start_index, length, unit):
        return {
            a: self.registers.get(a, 0)
            for a in range(start_index, start_index + length)
        }


@pytest.mark.parametrize(
    "registers",
    [
        # Live MOD TL3-XH.
        {43: 5400, 44: 2051, 73: 25, 88: 308, 3001: 0x4142},
        # MOD 12KTL3-HU, from a register scan.
        {43: 5401, 44: 2051, 73: 100, 88: 1332, 3001: 0x4142},
    ],
)
def test_autodetect_recognises_mod_hybrids(registers):
    """Neither version register matches a protocol range on these models."""
    info = asyncio.run(get_device_info(_RegisterDevice(registers), 1))

    assert info is not None
    assert default_device_type(info) is DeviceTypes.HYBRID_120
    assert info.serial_number == "AB"  # holding 3001, not the empty 23
    assert info.mppt_trackers == 2  # not the 8 that holding 44 claims


def test_autodetect_does_not_take_a_wit_for_a_mod_hybrid():
    """WIT codes (56xx) share the 0x1500 prefix but are different hardware."""
    device = _RegisterDevice({43: 5603, 88: 124})
    info = asyncio.run(get_device_info(device, 1))
    assert default_device_type(info) is DeviceTypes.INVERTER_120


def test_autodetect_continues_when_the_device_code_read_is_rejected():
    from growatt_api.exception import ModbusException

    class _RejectsCode(_VersionDevice):
        async def read_holding_registers(self, start_index, length, unit):
            raise ModbusException("illegal data address")

    result = asyncio.run(get_device_info(_RejectsCode(1.24, 0.0), 1))
    assert result is not None and result.modbus_version == 1.24
