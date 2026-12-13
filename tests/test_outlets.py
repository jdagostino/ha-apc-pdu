"""Exercise outlet entities and SNMP requests without a real PDU."""
import unittest
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pysnmp.proto.rfc1902 import Integer32
from pysnmp.proto.rfc1905 import NoSuchObject
from pysnmp.smi import builder, view

from custom_components.apc_pdu.button import APCPDUArmButton, APCPDURebootButton, _outlet_buttons
from custom_components.apc_pdu.config_flow import APCPDUOptionsFlow
from custom_components.apc_pdu.const import DOMAIN, CONFIRMATION_TIMEOUT
from custom_components.apc_pdu.coordinator import APCPDUCoordinator
from custom_components.apc_pdu.sensor import APCPDUPowerSensor
from custom_components.apc_pdu.snmp import APCPDUClient
from custom_components.apc_pdu.switch import APCPDUOutletSwitch


class OutletTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant("/tmp")
        self.client = AsyncMock(spec=APCPDUClient)
        self.entry = Mock(spec=ConfigEntry, entry_id="entry", data={"name": "PDU"})
        with patch("homeassistant.helpers.frame.report_usage"):
            self.coordinator = APCPDUCoordinator(
                self.hass, self.client, self.entry, 8, protected_outlets=frozenset({2, 3, 7})
            )
        self.coordinator.data = dict.fromkeys(range(1, 9), True)
        self.outlet = APCPDUOutletSwitch(self.coordinator, 7)
        self.arm = APCPDUArmButton(self.coordinator, 7)
        self.reboot = APCPDURebootButton(self.coordinator, 7)

    async def test_blocks_protected_off_and_reboot(self):
        with self.assertRaises(HomeAssistantError):
            await self.outlet.async_turn_off()
        with self.assertRaises(HomeAssistantError):
            await self.reboot.async_press()
        self.client.set_outlet.assert_not_awaited()
        self.client.reboot_outlet.assert_not_awaited()

    async def test_arm_is_local_to_outlet_and_consumed(self):
        await self.arm.async_press()
        with self.assertRaises(HomeAssistantError):
            await self.coordinator.async_reboot_outlet(3)
        await self.reboot.async_press()
        with self.assertRaises(HomeAssistantError):
            await self.outlet.async_turn_off()
        self.client.reboot_outlet.assert_awaited_once_with(7)
        self.client.set_outlet.assert_not_awaited()

    async def test_expired_arm_blocks_off(self):
        with patch("custom_components.apc_pdu.coordinator.monotonic", return_value=100):
            await self.arm.async_press()
        with patch("custom_components.apc_pdu.coordinator.monotonic", return_value=100 + CONFIRMATION_TIMEOUT):
            with self.assertRaises(HomeAssistantError):
                await self.outlet.async_turn_off()
        self.client.set_outlet.assert_not_awaited()

    async def test_failed_off_consumes_approval(self):
        self.client.set_outlet.side_effect = RuntimeError("timeout")
        await self.arm.async_press()
        with self.assertRaisesRegex(RuntimeError, "timeout"):
            await self.outlet.async_turn_off()
        with self.assertRaises(HomeAssistantError):
            await self.reboot.async_press()
        self.client.set_outlet.assert_awaited_once_with(7, False)
        self.client.reboot_outlet.assert_not_awaited()

    async def test_unprotected_reboot_and_protected_on_do_not_require_arm(self):
        await APCPDURebootButton(self.coordinator, 4).async_press()
        with patch.object(self.outlet, "async_write_ha_state"):
            await self.outlet.async_turn_on()
        self.client.reboot_outlet.assert_awaited_once_with(4)
        self.client.set_outlet.assert_awaited_once_with(7, True)

    async def test_button_counts_and_stable_ids(self):
        buttons = list(_outlet_buttons(self.coordinator))
        self.assertEqual(sum(isinstance(b, APCPDURebootButton) for b in buttons), 8)
        self.assertEqual(
            {b.unique_id for b in buttons if isinstance(b, APCPDUArmButton)},
            {"entry_arm_2", "entry_arm_3", "entry_arm_7"},
        )
        self.assertEqual(self.outlet.unique_id, "entry_outlet_7")

    async def test_options_keep_existing_entries_unprotected_by_default(self):
        self.entry.options = {}
        flow = APCPDUOptionsFlow()
        flow.flow_id = "test-flow"
        flow.handler = DOMAIN
        with patch.object(APCPDUOptionsFlow, "config_entry", self.entry):
            form = await flow.async_step_init()
        schema = form["data_schema"]
        self.assertEqual(schema({"outlet_count": 0, "scan_interval": 10})["protected_outlets"], [])
        self.assertEqual(
            schema({"outlet_count": 0, "scan_interval": 10, "protected_outlets": ["2", "7"]})["protected_outlets"],
            ["2", "7"],
        )

    async def test_watts_feed_power_sensor_and_unavailable_is_not_zero(self):
        self.client.get_all_outlet_states.return_value = self.coordinator.data
        self.client.get_load_metrics.side_effect = [(1.8, 1, 216), (0.0, 1, 0), (2.1, 1, None)]
        sensor = APCPDUPowerSensor(self.coordinator)
        for expected in (216, 0, None):
            await self.coordinator._async_update_data()
            self.assertEqual(sensor.native_value, expected)
            self.assertEqual(sensor.available, expected is not None)
        self.assertEqual(sensor.native_unit_of_measurement, "W")
        self.assertEqual(sensor.state_class, "measurement")


class SNMPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = Mock()
        with patch.object(APCPDUClient, "_make_fresh_engine", return_value=self.engine):
            self.client = APCPDUClient("192.0.2.1", 161, "testing", "none", "", "none", "")
        self.mib = view.MibViewController(builder.MibBuilder())

    async def test_reboot_uses_one_set_with_reboot_value_and_no_retry(self):
        async def fake_set(engine, auth, target, context, varbind):
            varbind.resolve_with_mib(self.mib)
            self.assertEqual(str(varbind[0].get_oid()), "1.3.6.1.4.1.318.1.1.4.4.2.1.3.7")
            self.assertIsInstance(varbind[1], Integer32)
            self.assertEqual(int(varbind[1]), 3)
            return None, 0, 0, [varbind]

        write_engine = Mock()
        with (
            patch.object(self.client, "_make_fresh_engine", return_value=write_engine),
            patch("custom_components.apc_pdu.snmp.UdpTransportTarget.create", new_callable=AsyncMock) as transport,
            patch("custom_components.apc_pdu.snmp.set_cmd", side_effect=fake_set) as send,
        ):
            await self.client.reboot_outlet(7)
        send.assert_awaited_once()
        transport.assert_awaited_once_with(("192.0.2.1", 161), timeout=5, retries=0)
        write_engine.close_dispatcher.assert_called_once()
        self.engine.close_dispatcher.assert_not_called()

    async def test_missing_watts_does_not_discard_current(self):
        async def fake_get(engine, auth, target, context, *objects):
            for obj in objects:
                obj.resolve_with_mib(self.mib)
            self.assertEqual(str(objects[-1][0].get_oid()), "1.3.6.1.4.1.318.1.1.12.1.16.0")
            return None, 0, 0, [(None, Integer32(18)), (None, Integer32(1)), (None, NoSuchObject())]

        with (
            patch.object(self.client, "_transport", new_callable=AsyncMock),
            patch("custom_components.apc_pdu.snmp.get_cmd", side_effect=fake_get) as get,
        ):
            self.assertEqual(await self.client.get_load_metrics(), (1.8, 1, None))
        get.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
