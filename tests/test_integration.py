"""End to end tests: setup, discovery, status, events, services, options."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.netorbit.const import DOMAIN

from .conftest import GATEWAY, MAC_A, MAC_B, MAC_C, SUBNET


def _entry(mode: str = "auto", **opts) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="NetOrbit",
        unique_id=SUBNET,
        data={"subnet": SUBNET, "gateway": GATEWAY},
        options={"mode": mode, "ping_interval": 60, "discovery_interval": 300, "stale_hours": 24, "ignore_random_mac": True, **opts},
    )


def _node_states(hass: HomeAssistant) -> dict[str, object]:
    out = {}
    for st in hass.states.async_all("sensor"):
        if st.attributes.get("netorbit") and st.attributes.get("kind") not in ("summary", "internet"):
            out[st.attributes["label"]] = st
    return out


def _summary(hass: HomeAssistant):
    return next(s for s in hass.states.async_all("sensor") if s.attributes.get("kind") == "summary")


async def _advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    for _ in range(3):
        await hass.async_block_till_done(wait_background_tasks=True)


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set the entry up and wait for the first network scan, which runs in the background."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED


async def test_user_flow(hass: HomeAssistant, fake_net) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"subnet": "192.0.2.0/24", "gateway": "203.0.113.1", "mode": "auto", "ping_interval": 60}
    )
    assert result["errors"] == {"gateway": "gateway_outside"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"subnet": "10.0.0.0/16", "gateway": "10.0.0.1", "mode": "auto", "ping_interval": 60}  # example-ok: synthetic test value
    )
    assert result["errors"] == {"subnet": "subnet_too_large"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"subnet": "192.0.2.9/24", "gateway": GATEWAY, "mode": "manual", "ping_interval": 120}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"subnet": "192.0.2.0/24", "gateway": GATEWAY}
    assert result["options"]["mode"] == "manual"
    assert result["options"]["hubs"][0]["id"] == "gateway"
    # The "setup finished" dialog points people to adding the card.
    assert result["description_placeholders"]["guide_url"].endswith("#add-the-map-to-a-dashboard")
    await hass.async_block_till_done()

    dup = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    dup = await hass.config_entries.flow.async_configure(
        dup["flow_id"], {"subnet": "192.0.2.0/24", "gateway": GATEWAY, "mode": "auto", "ping_interval": 60}
    )
    assert dup["type"] is FlowResultType.ABORT


async def test_auto_mode_discovers_and_tracks(hass: HomeAssistant, fake_net) -> None:
    fake_net.alive = {GATEWAY, "192.0.2.10", "192.0.2.11", "192.0.2.12"}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01", "192.0.2.10": MAC_A, "192.0.2.11": MAC_B, "192.0.2.12": MAC_C}
    events = async_capture_events(hass, "netorbit_new_device")
    await _setup(hass, _entry("auto"))

    nodes = _node_states(hass)
    # router hub + two real MACs; the randomized MAC is ignored, the gateway is not a device
    assert set(nodes) == {"Router", "Device 53:0B", "Device 53:0C"}
    assert all(s.state == "online" for s in nodes.values())
    assert nodes["Device 53:0B"].attributes["link"] == "hub:gateway"
    assert nodes["Router"].attributes["kind"] == "hub"
    assert nodes["Router"].attributes["link"] is None
    assert _summary(hass).state == "2"
    # the very first sweep fills the map quietly
    assert events == []


async def test_new_device_event_and_manual_mode(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    events = async_capture_events(hass, "netorbit_new_device")
    entry = _entry("manual")
    await _setup(hass, entry)

    # manual mode: found but not tracked, listed as new
    assert set(_node_states(hass)) == {"Router"}
    new = _summary(hass).attributes["new_devices"]
    assert [d["mac"] for d in new] == [MAC_B.upper()]

    # a device joins later and the next sweep announces it
    fake_net.alive.add("192.0.2.12")
    fake_net.arp["192.0.2.12"] = MAC_C
    await _advance(hass, freezer, 301)
    assert [e.data["mac"] for e in events] == [MAC_C]

    # track one through the service, ignore the other
    await hass.services.async_call(DOMAIN, "track_device", {"mac": MAC_B, "name": "Kitchen Speaker", "sleepy": True}, blocking=True)
    await hass.services.async_call(DOMAIN, "ignore_device", {"mac": MAC_C}, blocking=True)
    await hass.async_block_till_done()
    nodes = _node_states(hass)
    assert "Kitchen Speaker" in nodes
    assert nodes["Kitchen Speaker"].attributes["sleepy"] is True
    assert nodes["Kitchen Speaker"].attributes["icon"] == "mdi:speaker"
    assert _summary(hass).attributes["new_devices"] == []
    assert entry.options["ignored"] == [MAC_C]


async def test_stale_and_recovered(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    stale = async_capture_events(hass, "netorbit_device_stale")
    back = async_capture_events(hass, "netorbit_device_recovered")
    await _setup(hass, _entry("auto"))
    name = "Device 53:0B"

    fake_net.alive.discard("192.0.2.11")
    await _advance(hass, freezer, 61)
    assert _node_states(hass)[name].state == "recent"

    await _advance(hass, freezer, 25 * 3600)
    assert _node_states(hass)[name].state == "stale"
    assert [e.data["name"] for e in stale] == [name]

    fake_net.alive.add("192.0.2.11")
    await _advance(hass, freezer, 61)
    assert _node_states(hass)[name].state == "online"
    assert [e.data["name"] for e in back] == [name]


async def test_address_handed_to_another_device(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """A device that leaves doesn't stay online because DHCP gave its address to another one."""
    mac_d = "00:00:5e:00:53:0d"
    fake_net.alive = {GATEWAY, "192.0.2.11", "192.0.2.12"}
    fake_net.arp = {"192.0.2.11": MAC_B, "192.0.2.12": mac_d}
    await _setup(hass, _entry("auto"))
    gone, moved = "Device 53:0B", "Device 53:0D"
    assert _node_states(hass)[gone].state == "online"

    # B leaves; D renews onto B's old address before the next sweep
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": mac_d}
    await _advance(hass, freezer, 61)
    assert _node_states(hass)[gone].state == "recent"

    # the sweep finds D at its new address
    await _advance(hass, freezer, 300)
    assert _node_states(hass)[moved].state == "online"
    assert _node_states(hass)[moved].attributes["ip"] == "192.0.2.11"
    assert _node_states(hass)[gone].state == "recent"


@pytest.mark.parametrize("named", [False, True])
async def test_device_that_left_before_the_upgrade_goes_offline(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory, named: bool) -> None:
    """A store from before 0.3.0 has no arp_ip. A device that had already left, whose address
    went to another device, still goes offline once a sweep sees the address on the other MAC (#65)."""
    mac_d = "00:00:5e:00:53:0d"
    fake_net.alive = {GATEWAY, "192.0.2.11", "192.0.2.12"}
    fake_net.arp = {"192.0.2.11": MAC_B, "192.0.2.12": mac_d}
    entry = _entry("auto")
    await _setup(hass, entry)
    gone = "Device 53:0B"
    if named:
        await hass.services.async_call(DOMAIN, "track_device", {"mac": MAC_B, "name": "Old Pi"}, blocking=True)
        gone = "Old Pi"
    assert _node_states(hass)[gone].state == "online"

    # B left before the upgrade and D has its address; the upgraded store knows no arp_ip yet
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": mac_d}
    for rec in entry.runtime_data._seen.values():
        rec.pop("arp_ip", None)
    await _advance(hass, freezer, 61)
    await _advance(hass, freezer, 300)
    await _advance(hass, freezer, 25 * 3600)
    assert _node_states(hass)[gone].state == "stale"

async def test_hub_mac_not_in_arp_still_answers(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """A hub given a MAC that ARP never shows at its address (its base MAC, next to the LAN MAC
    ARP has) still gets credit for its replies."""
    fake_net.alive = {GATEWAY, "192.0.2.20"}
    fake_net.arp = {"192.0.2.20": "00:00:5e:00:53:21"}
    await _setup(hass, _entry("auto"))
    await hass.services.async_call(
        DOMAIN, "add_hub", {"name": "Hallway AP", "type": "access_point", "ip": "192.0.2.20", "mac": "00:00:5e:00:53:20"}, blocking=True
    )
    await _advance(hass, freezer, 61)
    assert _node_states(hass)["Hallway AP"].state == "online"
    await _advance(hass, freezer, 25*3600)
    assert _node_states(hass)["Hallway AP"].state == "online"


async def test_device_mac_not_in_arp_still_answers(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """A device tracked by a MAC that ARP never shows at its address (entered by hand for a
    device behind a MAC-NAT repeater, where ARP has the repeater's MAC) still gets credit."""
    fake_net.alive = {GATEWAY}
    await _setup(hass, _entry("auto"))
    await hass.services.async_call(DOMAIN, "track_device", {"mac": MAC_B, "ip": "192.0.2.30", "name": "Garden Cam"}, blocking=True)

    fake_net.alive.add("192.0.2.30")
    fake_net.arp = {"192.0.2.30": MAC_C}
    await _advance(hass, freezer, 61)
    assert _node_states(hass)["Garden Cam"].state == "online"
    # a sweep finds the repeater's MAC at that address; the camera keeps its credit
    await _advance(hass, freezer, 301)
    await _advance(hass, freezer, 25*3600)
    assert _node_states(hass)["Garden Cam"].state == "online"


async def test_addressless_hubs_follow_what_is_behind_them(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """Hubs with no address can't be pinged, so they take their status from the devices behind
    them (through other addressless hubs too) instead of turning stale once the window passes."""
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    stale = async_capture_events(hass, "netorbit_device_stale")
    hubs = [
        {"id": "shop", "name": "Shop Switch", "host": None, "type": "switch", "parent": "gateway"},
        {"id": "bed", "name": "Bed Switch", "host": None, "type": "switch", "parent": "shop"},
        {"id": "spare", "name": "Spare Switch", "host": None, "type": "switch", "parent": "gateway"},
    ]
    await _setup(hass, _entry("manual", hubs=hubs, devices={MAC_B: {"name": "Desk PC", "hub": "bed"}}))

    def states() -> dict[str, str]:
        nodes = _node_states(hass)
        return {n: nodes[n].state for n in ("Desk PC", "Bed Switch", "Shop Switch", "Spare Switch")}

    assert states() == {"Desk PC": "online", "Bed Switch": "online", "Shop Switch": "online", "Spare Switch": "unknown"}

    # well past the window, still green while the device behind them answers
    await _advance(hass, freezer, 25 * 3600)
    assert states() == {"Desk PC": "online", "Bed Switch": "online", "Shop Switch": "online", "Spare Switch": "unknown"}
    assert stale == []

    # once everything behind them is stale, so are they
    fake_net.alive.discard("192.0.2.11")
    await _advance(hass, freezer, 61)
    assert states()["Shop Switch"] == "recent"
    await _advance(hass, freezer, 25 * 3600)
    assert states() == {"Desk PC": "stale", "Bed Switch": "stale", "Shop Switch": "stale", "Spare Switch": "unknown"}
    assert sorted(e.data["name"] for e in stale) == ["Bed Switch", "Desk PC", "Shop Switch"]


async def test_addressless_hub_recovers_with_the_device_behind_it(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """The hub goes stale with its only device and fires the recovered event when it comes back."""
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    back = async_capture_events(hass, "netorbit_device_recovered")
    hubs = [{"id": "shop", "name": "Shop Switch", "host": None, "type": "switch", "parent": "gateway"}]
    await _setup(hass, _entry("manual", hubs=hubs, devices={MAC_B: {"name": "Desk PC", "hub": "shop"}}))

    fake_net.alive.discard("192.0.2.11")
    await _advance(hass, freezer, 61)
    await _advance(hass, freezer, 25 * 3600)
    nodes = _node_states(hass)
    assert (nodes["Desk PC"].state, nodes["Shop Switch"].state) == ("stale", "stale")
    assert back == []

    fake_net.alive.add("192.0.2.11")
    await _advance(hass, freezer, 61)
    nodes = _node_states(hass)
    assert (nodes["Desk PC"].state, nodes["Shop Switch"].state) == ("online", "online")
    assert sorted(e.data["name"] for e in back) == ["Desk PC", "Shop Switch"]


async def test_addressless_hub_with_only_a_sleeping_device_stays_grey(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """A sleepy device that is off doesn't count, so the hub is unknown (grey) and never stale."""
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    stale = async_capture_events(hass, "netorbit_device_stale")
    hubs = [{"id": "shop", "name": "Shop Switch", "host": None, "type": "switch", "parent": "gateway"}]
    await _setup(hass, _entry("manual", hubs=hubs, devices={MAC_B: {"name": "Shop TV", "hub": "shop", "sleepy": True}}))
    nodes = _node_states(hass)
    assert (nodes["Shop TV"].state, nodes["Shop Switch"].state) == ("online", "online")

    # the TV goes to sleep and stays off past the window
    fake_net.alive.discard("192.0.2.11")
    await _advance(hass, freezer, 61)
    nodes = _node_states(hass)
    assert (nodes["Shop TV"].state, nodes["Shop Switch"].state) == ("recent", "unknown")
    await _advance(hass, freezer, 25 * 3600)
    nodes = _node_states(hass)
    assert (nodes["Shop TV"].state, nodes["Shop Switch"].state) == ("stale", "unknown")
    assert stale == []


async def test_addressless_hub_follows_a_pingable_hub_behind_it(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """A hub that has an address is judged by its ping, and the addressless hub above it follows it."""
    fake_net.alive = {GATEWAY, "192.0.2.5"}
    hubs = [
        {"id": "shop", "name": "Shop Switch", "host": None, "type": "switch", "parent": "gateway"},
        {"id": "ap", "name": "Shop AP", "host": "192.0.2.5", "type": "access_point", "parent": "shop"},
    ]
    stale = async_capture_events(hass, "netorbit_device_stale")
    back = async_capture_events(hass, "netorbit_device_recovered")
    await _setup(hass, _entry("manual", hubs=hubs))

    def states() -> tuple[str, str]:
        nodes = _node_states(hass)
        return nodes["Shop AP"].state, nodes["Shop Switch"].state

    assert states() == ("online", "online")
    await _advance(hass, freezer, 25 * 3600)
    assert states() == ("online", "online")

    fake_net.alive.discard("192.0.2.5")
    await _advance(hass, freezer, 61)
    assert states() == ("recent", "recent")
    await _advance(hass, freezer, 25 * 3600)
    assert states() == ("stale", "stale")
    assert sorted(e.data["name"] for e in stale) == ["Shop AP", "Shop Switch"]

    fake_net.alive.add("192.0.2.5")
    await _advance(hass, freezer, 61)
    assert states() == ("online", "online")
    assert sorted(e.data["name"] for e in back) == ["Shop AP", "Shop Switch"]


async def test_options_hubs_and_devices(hass: HomeAssistant, fake_net) -> None:
    fake_net.alive = {GATEWAY, "192.0.2.5", "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    entry = _entry("auto")
    await _setup(hass, entry)

    # add an access point hub
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["type"] is FlowResultType.MENU
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "add_hub"})
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"name": "Hallway AP", "host": "192.0.2.5", "type": "access_point", "parent": "gateway"}
    )
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert [h["id"] for h in entry.options["hubs"]] == ["gateway", "hallway_ap"]

    # move the device under the AP and rename it
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "edit_device"})
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"device": MAC_B})
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"name": "Office Printer", "hub": "hallway_ap", "sleepy": False}
    )
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    nodes = _node_states(hass)
    assert nodes["Office Printer"].attributes["link"] == "hub:hallway_ap"
    assert nodes["Office Printer"].attributes["icon"] == "mdi:printer"
    assert nodes["Hallway AP"].attributes["link"] == "hub:gateway"
    assert nodes["Hallway AP"].state == "online"

    # a hub cannot become its own ancestor
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "edit_hub"})
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"hub": "gateway"})
    assert flow["step_id"] == "edit_hub_details"
    assert "parent" not in flow["data_schema"].schema

    # removing the hub moves its device back to the router
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "edit_hub"})
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"hub": "hallway_ap"})
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"name": "Hallway AP", "type": "access_point", "parent": "gateway", "remove": True}
    )
    await hass.async_block_till_done()
    nodes = _node_states(hass)
    assert "Hallway AP" not in nodes
    assert nodes["Office Printer"].attributes["link"] == "hub:gateway"


async def test_stop_tracking_removes_entity(hass: HomeAssistant, fake_net) -> None:
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    entry = _entry("auto")
    await _setup(hass, entry)
    reg = er.async_get(hass)
    before = {e.entity_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)}

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "edit_device"})
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"device": MAC_B})
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"hub": "gateway", "sleepy": False, "stop_tracking": True})
    await hass.async_block_till_done()
    after = {e.entity_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)}
    assert len(after) == len(before) - 1
    assert "Device 53:0B" not in _node_states(hass)


async def test_diagnostics_redacts(hass: HomeAssistant, fake_net) -> None:
    from custom_components.netorbit.diagnostics import async_get_config_entry_diagnostics

    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    entry = _entry("auto", snmp_community="hunter2secret", dismissed_hubs=["00:00:5e:00:53:99"])
    await _setup(hass, entry)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert "hunter2secret" not in repr(diag)
    assert "53:99" not in repr(diag)
    text = repr(diag)
    assert "192.0.2" not in text
    assert MAC_B not in text.lower()
    assert diag["nodes"]


async def test_unload(hass: HomeAssistant, fake_net) -> None:
    entry = _entry("auto")
    await _setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_names_from_other_integrations(hass: HomeAssistant, fake_net) -> None:
    """Real names win over MAC-named duplicates; device trackers and ping sensors fill the gaps."""
    from homeassistant.helpers import device_registry as dr

    fake_net.alive = {GATEWAY, "192.0.2.10", "192.0.2.11", "192.0.2.12"}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01", "192.0.2.10": MAC_A, "192.0.2.11": MAC_B, "192.0.2.12": MAC_C}
    MAC_D, MAC_E = "00:00:5e:00:53:0d", "00:00:5e:00:53:0e"
    fake_net.alive |= {"192.0.2.13", "192.0.2.14"}
    fake_net.arp.update({"192.0.2.13": MAC_D, "192.0.2.14": MAC_E})

    dev_reg = dr.async_get(hass)
    # The same speaker under two integrations: one named after its MAC, one with a real name.
    for title, name in (("Renderer", MAC_E), ("Speaker", "Pool")):
        other = MockConfigEntry(domain="test", title=title)
        other.add_to_hass(hass)
        dev_reg.async_get_or_create(
            config_entry_id=other.entry_id, connections={(dr.CONNECTION_NETWORK_MAC, MAC_E)}, name=name
        )
    # A device tracker that knows MAC_B by name, and one named after its MAC (useless).
    hass.states.async_set("device_tracker.thermostat", "home", {"mac": MAC_B, "friendly_name": "Hall Thermostat"})
    hass.states.async_set("device_tracker.x", "home", {"mac": MAC_C, "friendly_name": f"{MAC_C} Acme 53:0C"})
    # A ping sensor the user set up by hand for 192.0.2.13.
    ping = MockConfigEntry(domain="ping", title="192.0.2.13", data={}, options={"host": "192.0.2.13"})
    ping.add_to_hass(hass)
    er.async_get(hass).async_get_or_create("binary_sensor", "ping", "p13", config_entry=ping, suggested_object_id="ping_nas")
    hass.states.async_set("binary_sensor.ping_nas", "on", {"friendly_name": "Ping NAS"})

    # Bonjour fills in a name when nothing else in Home Assistant knows the device.
    fake_net.mdns["192.0.2.12"] = "Alexs-MacBook.local."

    await _setup(hass, _entry("auto"))
    names = set(_node_states(hass))
    assert {"Pool", "Hall Thermostat", "NAS", "Alexs MacBook"} <= names
    assert not any(":" in n and n.count(":") >= 5 for n in names)


@pytest.mark.parametrize("tracker_on", [False, True])
async def test_tracker_only_devices_are_not_gear(hass: HomeAssistant, fake_net, tracker_on: bool) -> None:
    """Home Assistant 2026.11 gives every router client's tracker a device of its own, mostly turned off.

    Such a device must not make a client look like network gear, and its generated name must not
    replace the name NetOrbit found, whether the tracker is off or on. A name the user gave it
    still counts, and its maker and model are kept.
    """
    from homeassistant.helpers import device_registry as dr

    from custom_components.netorbit.sources import registry_by_mac

    MAC_D = "00:00:5e:00:53:0d"
    fake_net.alive = {GATEWAY, "192.0.2.11", "192.0.2.12", "192.0.2.13"}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01", "192.0.2.11": MAC_B, "192.0.2.12": MAC_C, "192.0.2.13": MAC_D}
    fake_net.mdns["192.0.2.12"] = "Porch-Light.local."
    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    router = MockConfigEntry(domain="unifi", title="Router")
    scanner = MockConfigEntry(domain="nmap_tracker", title="Scanner")
    router.add_to_hass(hass)
    scanner.add_to_hass(hass)
    # As 2026.11 leaves them: a client the router knows by an alias that reads like gear, one the
    # scanner named after its maker and part of its MAC, and one the user renamed.
    devices = {}
    for owner, mac, name in ((router, MAC_B, "Hallway Switch"), (scanner, MAC_C, "Acme 00:53:0C"), (router, MAC_D, "esp-0d")):
        devices[mac] = dev_reg.async_get_or_create(
            config_entry_id=owner.entry_id, connections={(dr.CONNECTION_NETWORK_MAC, mac)}, name=name,
            manufacturer="Acme", model="Pump 2" if mac == MAC_D else None,
        )
        ent = ent_reg.async_get_or_create(
            "device_tracker", owner.domain, mac, config_entry=owner, device_id=devices[mac].id,
            disabled_by=None if tracker_on else er.RegistryEntryDisabler.INTEGRATION,
        )
        if tracker_on:
            # The tracker has no name of its own, so its state carries the device's name.
            hass.states.async_set(ent.entity_id, "home", {"mac": mac, "friendly_name": name})
    dev_reg.async_update_device(devices[MAC_D].id, name_by_user="Garden Pump")

    entry = _entry("auto")
    await _setup(hass, entry)
    assert [h["name"] for h in entry.options["hubs"] if h["name"] == "Hallway Switch"] == []
    assert entry.runtime_data._suggestions == []
    nodes = _node_states(hass)
    # A tracker that is on still names its client by the router's alias, as before 2026.11.
    assert nodes["Hallway Switch" if tracker_on else "Device 53:0B"].attributes["kind"] == "device"
    assert {"Porch Light", "Garden Pump"} <= set(nodes)
    pump = registry_by_mac(hass)[MAC_D]
    assert (pump.name, pump.manufacturer, pump.model, pump.domain) == ("Garden Pump", "Acme", "Pump 2", "unifi")


async def test_old_installs_look_names_up_again(hass: HomeAssistant, fake_net) -> None:
    """A device checked recently by an older version gets looked up again by the new one."""
    fake_net.alive = {GATEWAY, "192.0.2.12"}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01", "192.0.2.12": MAC_C}
    entry = _entry("auto")
    await _setup(hass, entry)
    assert "Device 53:0C" in _node_states(hass)

    # Now the device would answer Bonjour, but its record looks like an older version
    # checked it a moment ago (no lookup version stored).
    fake_net.mdns["192.0.2.12"] = "Office-Mac.local."
    for rec in entry.runtime_data._seen.values():
        rec.pop("dns_version", None)
    await hass.services.async_call(DOMAIN, "scan_now", {}, blocking=True)
    await hass.async_block_till_done()
    assert "Office Mac" in _node_states(hass)


def _internet(hass: HomeAssistant):
    return next((s for s in hass.states.async_all("sensor") if s.attributes.get("kind") == "internet"), None)


async def test_internet_check(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """The Internet node is online while a public resolver answers, turns red (stale) after two
    missed rounds while the router still answers, and is unknown when the router is down too."""
    fake_net.alive = {GATEWAY, "1.1.1.1", "8.8.8.8"}
    down = async_capture_events(hass, "netorbit_internet_down")
    up = async_capture_events(hass, "netorbit_internet_up")
    stale = async_capture_events(hass, "netorbit_device_stale")
    await _setup(hass, _entry("auto"))
    assert _internet(hass).state == "online"

    fake_net.alive -= {"1.1.1.1", "8.8.8.8"}
    await _advance(hass, freezer, 61)
    assert _internet(hass).state == "online"  # one missed round is not an outage
    await _advance(hass, freezer, 61)
    assert _internet(hass).state == "stale"
    assert len(down) == 1 and stale == []

    fake_net.alive.discard(GATEWAY)
    await _advance(hass, freezer, 61)
    assert _internet(hass).state == "unknown"  # router down too: can't tell

    fake_net.alive |= {GATEWAY, "8.8.8.8"}
    await _advance(hass, freezer, 61)
    assert _internet(hass).state == "online"
    assert len(up) == 0  # it went stale -> unknown -> online, not stale -> online

    fake_net.alive -= {"8.8.8.8"}
    await _advance(hass, freezer, 61)
    await _advance(hass, freezer, 61)
    fake_net.alive.add("1.1.1.1")
    await _advance(hass, freezer, 61)
    assert len(down) == 2 and len(up) == 1


async def test_internet_check_can_be_turned_off(hass: HomeAssistant, fake_net) -> None:
    fake_net.alive = {GATEWAY, "1.1.1.1"}
    pinged: list[str] = []
    real = fake_net.multiping

    async def spy(addresses, **kwargs):
        pinged.extend(addresses)
        return await real(addresses, **kwargs)

    fake_net.multiping = spy
    await _setup(hass, _entry("auto", check_internet=False))
    assert _internet(hass) is None
    assert "1.1.1.1" not in pinged and "8.8.8.8" not in pinged


async def test_prefer_dns_names(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """Turning the option on keeps every name already on the map (apart from made-up hub names like
    Router); devices first seen afterwards get the network's name ahead of other integrations' (#106)."""
    fake_net.alive = {GATEWAY, "192.0.2.11", "192.0.2.12"}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01", "192.0.2.11": MAC_B, "192.0.2.12": MAC_C}
    fake_net.dns = {GATEWAY: "edge.home.example.", "192.0.2.11": "printer-hall.home.example"}
    hass.states.async_set("device_tracker.p", "home", {"mac": MAC_B, "friendly_name": "Hall Printer"})
    entry = _entry("auto")
    await _setup(hass, entry)
    coord = entry.runtime_data
    nodes = _node_states(hass)
    assert {"Router", "Hall Printer", "Device 53:0C"} <= set(nodes)
    assert nodes["Hall Printer"].attributes["fqdn"] == "printer-hall.home.example"
    assert nodes["Hall Printer"].attributes["hostname"] == "printer-hall"
    assert nodes["Router"].attributes["fqdn"] == "edge.home.example"
    assert nodes["Device 53:0C"].attributes["fqdn"] is None
    assert coord._prefer_dns_since is None

    freezer.tick(timedelta(minutes=1))
    hass.config_entries.async_update_entry(entry, options={**entry.options, "prefer_dns_names": True})
    await hass.async_block_till_done()
    nodes = _node_states(hass)
    # The made-up root name switches; the printer, already on the map, keeps its name.
    assert {"edge", "Hall Printer", "Device 53:0C"} <= set(nodes)
    assert "Router" not in nodes and "printer-hall" not in nodes
    since = coord._prefer_dns_since
    assert since

    # A device that turns up afterwards gets the network's name ahead of its tracker's.
    MAC_D, MAC_E = "00:00:5e:00:53:0d", "00:00:5e:00:53:0e"
    fake_net.alive |= {"192.0.2.13", "192.0.2.14"}
    fake_net.arp.update({"192.0.2.13": MAC_D, "192.0.2.14": MAC_E})
    fake_net.dns.update({"192.0.2.13": "laptop-ana.home.example", "192.0.2.14": "1234567-01-A-B1C23456D78901.home.example"})
    hass.states.async_set("device_tracker.d", "home", {"mac": MAC_D, "friendly_name": "Office Laptop"})
    freezer.tick(timedelta(minutes=1))
    await hass.services.async_call(DOMAIN, "scan_now", {}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    nodes = _node_states(hass)
    assert "laptop-ana" in nodes and "Office Laptop" not in nodes
    # A serial number is no name: the device gets the name it would get with no hostname.
    assert "Device 53:0E" in nodes
    assert nodes["Device 53:0E"].attributes["hostname"] == "1234567-01-A-B1C23456D78901"

    # A name a person typed is kept, for hubs and devices alike.
    await hass.services.async_call(DOMAIN, "update_hub", {"hub": "gateway", "name": "Core router"}, blocking=True)
    await hass.services.async_call(DOMAIN, "update_device", {"device": MAC_B, "name": "Lobby printer"}, blocking=True)
    await hass.async_block_till_done()
    nodes = _node_states(hass)
    assert {"Core router", "Lobby printer"} <= set(nodes)
    assert next(h for h in entry.options["hubs"] if h["id"] == "gateway")["name_auto"] is False

    # Clearing the device name goes back to the name it had before.
    await hass.services.async_call(DOMAIN, "update_device", {"device": MAC_B, "name": ""}, blocking=True)
    await hass.async_block_till_done()
    assert "Hall Printer" in _node_states(hass)

    # Off, a device turns up, then on again: the saved moment stays, and neither the device found
    # while it was off nor anything else already there is renamed.
    freezer.tick(timedelta(minutes=1))
    hass.config_entries.async_update_entry(entry, options={**entry.options, "prefer_dns_names": False})
    await hass.async_block_till_done()
    MAC_F = "00:00:5e:00:53:0f"
    fake_net.alive.add("192.0.2.15")
    fake_net.arp["192.0.2.15"] = MAC_F
    fake_net.dns["192.0.2.15"] = "tablet-kim.home.example"
    hass.states.async_set("device_tracker.f", "home", {"mac": MAC_F, "friendly_name": "Kitchen Tablet"})
    freezer.tick(timedelta(minutes=1))
    await hass.services.async_call(DOMAIN, "scan_now", {}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "Kitchen Tablet" in _node_states(hass)
    freezer.tick(timedelta(minutes=1))
    hass.config_entries.async_update_entry(entry, options={**entry.options, "prefer_dns_names": True})
    await hass.async_block_till_done()
    assert coord._prefer_dns_since == since
    nodes = _node_states(hass)
    assert {"Hall Printer", "laptop-ana", "Kitchen Tablet"} <= set(nodes)


async def test_prefer_dns_names_a_device_found_in_the_same_refresh(hass: HomeAssistant, fake_net) -> None:
    """A device the refresh right after turning the option on finds counts as found after it."""
    fake_net.alive = {GATEWAY}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01"}
    entry = _entry("auto")
    await _setup(hass, entry)
    fake_net.alive.add("192.0.2.13")
    fake_net.arp["192.0.2.13"] = "00:00:5e:00:53:0d"
    fake_net.dns["192.0.2.13"] = "laptop-ana.home.example"
    hass.states.async_set("device_tracker.d", "home", {"mac": "00:00:5e:00:53:0d", "friendly_name": "Office Laptop"})
    entry.runtime_data.request_sweep()
    hass.config_entries.async_update_entry(entry, options={**entry.options, "prefer_dns_names": True})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "laptop-ana" in _node_states(hass)


async def test_prefer_dns_new_device_event_uses_the_map_name(hass: HomeAssistant, fake_net, freezer: FrozenDateTimeFactory) -> None:
    """With Prefer DNS on, the new-device event names a device the way the map does."""
    fake_net.alive = {GATEWAY}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01"}
    await _setup(hass, _entry("auto", prefer_dns_names=True))
    events = async_capture_events(hass, "netorbit_new_device")
    freezer.tick(timedelta(minutes=1))
    fake_net.alive.add("192.0.2.13")
    fake_net.arp["192.0.2.13"] = "00:00:5e:00:53:0d"
    fake_net.dns["192.0.2.13"] = "laptop-ana.home.example"
    hass.states.async_set("device_tracker.d", "home", {"mac": "00:00:5e:00:53:0d", "friendly_name": "Office Laptop"})
    await hass.services.async_call(DOMAIN, "scan_now", {}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "laptop-ana" in _node_states(hass)
    assert [e.data["name"] for e in events] == ["laptop-ana"]


async def test_name_choice_moves_with_a_device_rekeyed_to_its_mac(hass: HomeAssistant, fake_net) -> None:
    """A device added by IP keeps its Prefer DNS name choice when it is re-keyed to its MAC,
    even if the option is off at that moment."""
    fake_net.alive = {GATEWAY}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01"}
    entry = _entry("auto")
    await _setup(hass, entry)
    coord = entry.runtime_data
    coord._seen["ip:192.0.2.13"] = {"first_seen": "2026-01-01T00:00:00+00:00", "net_name": True}
    opts = {**coord.opts, "devices": {"ip:192.0.2.13": {"name": ""}}, "ignored": []}
    mac = "00:00:5e:00:53:0d"
    assert coord._follow_dhcp(opts, {}, {"192.0.2.13": mac}, dt_util.utcnow())
    assert coord._seen[mac]["net_name"] is True


async def test_prefer_dns_hub_names(hass: HomeAssistant, fake_net) -> None:
    """Only hub names NetOrbit generated give way to the network's name. A detected hub named by
    another integration keeps that name, even though 0.4.0b1 marked it name_auto (#106)."""
    sw_mac, ap_mac = "00:00:5e:00:53:20", "00:00:5e:00:53:21"
    fake_net.alive = {GATEWAY, "192.0.2.20", "192.0.2.21"}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01", "192.0.2.20": sw_mac, "192.0.2.21": ap_mac}
    fake_net.dns = {"192.0.2.20": "sw-core.home.example", "192.0.2.21": "ap-hall.home.example"}
    hubs = [
        {"id": "gateway", "name": "Router", "host": GATEWAY, "type": "router", "parent": None, "name_auto": True},
        {"id": "core", "name": "Core Switch", "host": "192.0.2.20", "mac": sw_mac, "type": "switch",
         "parent": "gateway", "source": "controller", "name_auto": True},
        {"id": "ap", "name": "Acme access point 53:21", "host": "192.0.2.21", "mac": ap_mac, "type": "access_point",
         "parent": "gateway", "source": "detected", "name_auto": True},
    ]
    await _setup(hass, _entry("auto", hubs=hubs, prefer_dns_names=True, auto_hubs=False))
    names = set(_node_states(hass))
    assert {"Core Switch", "ap-hall"} <= names
    assert "Acme access point 53:21" not in names and "sw-core" not in names


async def test_hub_names_from_devices_localhost_and_ha(hass: HomeAssistant, fake_net) -> None:
    """A hub made from a device keeps a made-up device name only until the network has a better
    one; a hub 0.4.0b1 named "localhost" is renamed; a name typed in Home Assistant wins for hubs,
    with Prefer DNS off too (#104, #106)."""
    from homeassistant.helpers import device_registry as dr

    macs = {n: f"00:00:5e:00:53:{n}" for n in ("30", "31", "32", "33", "34", "35")}
    fake_net.alive = {GATEWAY, *(f"192.0.2.{n}" for n in macs)}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01", **{f"192.0.2.{n}": m for n, m in macs.items()}}
    fake_net.dns = {"192.0.2.30": "ap-garage.home.example"}
    other = MockConfigEntry(domain="test", title="Switches")
    other.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    dev = dev_reg.async_get_or_create(
        config_entry_id=other.entry_id, connections={(dr.CONNECTION_NETWORK_MAC, macs["32"])}, name="SW-8"
    )
    dev_reg.async_update_device(dev.id, name_by_user="Garage switch")

    def hub(n, name, **kw):
        return {"id": f"h{n}", "name": name, "host": f"192.0.2.{n}", "mac": macs[n], "type": "switch", "parent": "gateway", **kw}

    hubs = [
        {"id": "gateway", "name": "Router", "host": GATEWAY, "type": "router", "parent": None, "name_auto": True},
        hub("30", "Device 53:30", source="manual", name_auto=True),  # made from a device with no name
        hub("31", "localhost", source="detected", name_auto=True),  # what 0.4.0b1 could store
        hub("32", "Acme switch 53:32", source="detected", name_auto=True),
        hub("33", "Rack switch", source="manual", name_auto=False),
        hub("34", "1234567 01 A B1C23456D78901", source="detected", name_auto=True),  # a serial from 0.4.0b1
        hub("35", "localhost", source="manual", name_auto=True),  # made from a device 0.4.0b1 named localhost
        # No MAC and nothing answering at its address: never shown by its internal id.
        {"id": "h36", "name": "localhost", "host": "192.0.2.36", "type": "switch", "parent": "gateway",
         "source": "detected", "name_auto": True},
    ]
    entry = _entry("auto", hubs=hubs, auto_hubs=False)
    await _setup(hass, entry)
    names = set(_node_states(hass))
    # Prefer DNS off: the made-up device name stays, localhost goes, the HA name wins, the typed name stays.
    assert {"Device 53:30", "Switch 53:31", "Garage switch", "Rack switch", "Switch 53:34", "Device 53:35",
            "Device 192.0.2.36"} <= names
    assert "localhost" not in names and "h36" not in names and "1234567 01 A B1C23456D78901" not in names

    hass.config_entries.async_update_entry(entry, options={**entry.options, "prefer_dns_names": True})
    await hass.async_block_till_done()
    names = set(_node_states(hass))
    assert {"ap-garage", "Switch 53:31", "Garage switch", "Rack switch", "Switch 53:34", "Device 53:35"} <= names


async def test_prefer_dns_survives_a_naive_timestamp(hass: HomeAssistant, fake_net, hass_storage) -> None:
    """A stored first_seen without a time zone (edited by hand, say) doesn't break the refresh."""
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01", "192.0.2.11": MAC_B}
    entry = _entry("auto", prefer_dns_names=True)
    entry.add_to_hass(hass)
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry.entry_id}",
        "data": {"initialized": True, "prefer_dns_since": "2026-01-01T00:00:00",
                 "seen": {MAC_B: {"mac": MAC_B, "ip": "192.0.2.11", "discovered": True, "first_seen": "2026-02-01T00:00:00"}}},
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.last_update_success
    assert "Device 53:0B" in _node_states(hass)


async def test_localhost_and_ha_names(hass: HomeAssistant, fake_net, hass_storage) -> None:
    """"localhost" is no name, a stored one is dropped, and a name typed in Home Assistant beats
    the network's name with Prefer DNS on (#104)."""
    from homeassistant.helpers import device_registry as dr

    MAC_D = "00:00:5e:00:53:0d"
    fake_net.alive = {GATEWAY, "192.0.2.11", "192.0.2.12", "192.0.2.13"}
    fake_net.arp = {GATEWAY: "00:00:5e:00:53:01", "192.0.2.11": MAC_B, "192.0.2.12": MAC_C, "192.0.2.13": MAC_D}
    fake_net.mdns = {"192.0.2.11": "localhost.local.", "192.0.2.13": "Den-Speaker.local."}
    fake_net.dns = {"192.0.2.12": "LOCALHOST.localdomain."}
    other = MockConfigEntry(domain="test", title="Cast")
    other.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    dev = dev_reg.async_get_or_create(
        config_entry_id=other.entry_id, connections={(dr.CONNECTION_NETWORK_MAC, MAC_D)}, name="Speaker 2"
    )
    dev_reg.async_update_device(dev.id, name_by_user="Den speaker")

    entry = _entry("auto", prefer_dns_names=True)
    entry.add_to_hass(hass)
    # What 0.4.0b1 saved for the TV: "localhost" as its name.
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry.entry_id}",
        "data": {"initialized": True, "seen": {MAC_B: {
            "mac": MAC_B, "ip": "192.0.2.11", "discovered": True, "first_seen": "2026-01-01T00:00:00+00:00",
            "hostname": "localhost", "fqdn": "localhost.localdomain", "dns_version": 3,
            "dns_checked": "2099-01-01T00:00:00+00:00",
        }}},
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    nodes = _node_states(hass)
    assert "localhost" not in nodes
    assert nodes["Device 53:0B"].attributes["hostname"] is None
    assert nodes["Device 53:0B"].attributes["fqdn"] is None
    assert nodes["Device 53:0C"].attributes["hostname"] is None
    # First seen after Prefer DNS went on, but the name typed in Home Assistant still wins.
    assert "Den speaker" in nodes and "Den Speaker" not in nodes


async def test_import_checks_managed_by_and_fields(hass: HomeAssistant, fake_net) -> None:
    """An import goes through the same checks as the services: bad values are left out, the rest applies, and a
    broken value already saved can't make the refreshes fail."""
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    entry = _entry("auto")
    await _setup(hass, entry)
    coord = entry.runtime_data
    await hass.services.async_call(DOMAIN, "update_hub", {"hub": "gateway", "managed_by": "ISP", "fields": {"Model": "Edge 1"}}, blocking=True)
    await hass.async_block_till_done()

    exported = await hass.services.async_call(DOMAIN, "export_config", {}, blocking=True, return_response=True)
    exported["hubs"][0]["fields"] = "abc"  # not a mapping: the hub keeps the fields it has
    exported["hubs"][0]["managed_by"] = "m" * 501  # too long: the hub keeps its Managed by
    many = {f"F{i}": "v" for i in range(25)}
    exported["devices"][MAC_B] = {"name": "Printer", "managed_by": ["a", "list"], "fields": {"Ok": "fine", "Long": "y" * 501, "Rack": 2, **many}}
    res = await hass.services.async_call(DOMAIN, "import_config", {"data": exported}, blocking=True, return_response=True)
    await hass.async_block_till_done()
    # hub fields + hub managed_by + device managed_by + Long + Rack + the 6 fields past the limit of 20
    assert res["skipped"] == 11

    hub = next(h for h in entry.options["hubs"] if h["id"] == "gateway")
    assert hub["fields"] == {"Model": "Edge 1"} and hub["managed_by"] == "ISP"
    dev = entry.options["devices"][MAC_B]
    assert dev["name"] == "Printer" and "managed_by" not in dev
    assert list(dev["fields"]) == ["Ok", *[f"F{i}" for i in range(19)]]

    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.last_update_success
    assert _node_states(hass)["Printer"].attributes["fields"]["Ok"] == "fine"

    # A broken value saved some other way (an edit by hand) doesn't stop the refreshes either.
    opts = {**entry.options, "hubs": [{**h, "fields": "abc", "managed_by": 5} if h["id"] == "gateway" else h for h in entry.options["hubs"]]}
    hass.config_entries.async_update_entry(entry, options=opts)
    await hass.async_block_till_done()
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.last_update_success
    router = _node_states(hass)["Router"].attributes
    assert router["fields"] == {} and router["managed_by"] is None


async def test_managed_by_and_fields(hass: HomeAssistant, fake_net) -> None:
    """Free text on devices and hubs: services, attributes, export/import and the options flow."""
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    entry = _entry("auto")
    await _setup(hass, entry)

    await hass.services.async_call(
        DOMAIN, "update_device",
        {"device": MAC_B, "managed_by": "https://192.0.2.1/", "fields": {"Location": "Hall", "Owner": " Sam "}},
        blocking=True,
    )
    await hass.async_block_till_done()
    dev = _node_states(hass)["Device 53:0B"]
    assert dev.attributes["managed_by"] == "https://192.0.2.1/"
    assert dev.attributes["fields"] == {"Location": "Hall", "Owner": "Sam"}

    # An empty value removes a field, an empty managed_by removes it.
    await hass.services.async_call(
        DOMAIN, "update_device", {"device": MAC_B, "managed_by": "", "fields": {"Owner": None, "Serial": "ABC"}}, blocking=True
    )
    await hass.async_block_till_done()
    dev = _node_states(hass)["Device 53:0B"]
    assert dev.attributes["managed_by"] is None
    assert dev.attributes["fields"] == {"Location": "Hall", "Serial": "ABC"}

    # Hubs take the same fields.
    await hass.services.async_call(DOMAIN, "update_hub", {"hub": "gateway", "managed_by": "ISP", "fields": {"Model": "Edge 1"}}, blocking=True)
    await hass.async_block_till_done()
    assert _node_states(hass)["Router"].attributes["fields"] == {"Model": "Edge 1"}
    assert _node_states(hass)["Router"].attributes["managed_by"] == "ISP"

    # Too much text is refused with a readable error.
    with pytest.raises(Exception, match="500"):
        await hass.services.async_call(DOMAIN, "update_device", {"device": MAC_B, "fields": {"Notes": "x" * 501}}, blocking=True)

    # Exports carry the text; an import restores it.
    exported = await hass.services.async_call(DOMAIN, "export_config", {}, blocking=True, return_response=True)
    assert exported["devices"][MAC_B]["fields"] == {"Location": "Hall", "Serial": "ABC"}
    assert exported["hubs"][0]["fields"] == {"Model": "Edge 1"} and exported["hubs"][0]["managed_by"] == "ISP"
    await hass.services.async_call(DOMAIN, "update_device", {"device": MAC_B, "fields": {"Location": None, "Serial": None}}, blocking=True)
    await hass.async_block_till_done()
    assert _node_states(hass)["Device 53:0B"].attributes["fields"] == {}
    await hass.services.async_call(DOMAIN, "import_config", {"data": exported}, blocking=True)
    await hass.async_block_till_done()
    assert _node_states(hass)["Device 53:0B"].attributes["fields"] == {"Location": "Hall", "Serial": "ABC"}

    # The options flow edits the same text, one "Label: value" per line, and replaces the whole list.
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "edit_device"})
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"device": MAC_B})
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"hub": "gateway", "sleepy": False, "fields_text": "no separator"}
    )
    assert flow["type"] is FlowResultType.FORM and flow["errors"] == {"fields_text": "bad_fields"}
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"hub": "gateway", "sleepy": False, "managed_by": "Core switch", "fields_text": "Rack: 2\nNotes: spare"}
    )
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    dev = _node_states(hass)["Device 53:0B"]
    assert dev.attributes["managed_by"] == "Core switch"
    assert dev.attributes["fields"] == {"Rack": "2", "Notes": "spare"}

    # Diagnostics only count them.
    from homeassistant.components.diagnostics import REDACTED  # noqa: F401, PLC0415
    from custom_components.netorbit.diagnostics import async_get_config_entry_diagnostics  # noqa: PLC0415

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert all("Rack" not in str(n) and "Core switch" not in str(n) for n in diag["nodes"])
    assert any(n["field_count"] == 2 and n["has_managed_by"] for n in diag["nodes"])


async def test_clearing_edits_leaves_a_discovered_device_discovered(hass: HomeAssistant, fake_net) -> None:
    """An edit that leaves nothing set doesn't turn a discovered device into a hand-added one (#107)."""
    fake_net.alive = {GATEWAY, "192.0.2.10", "192.0.2.11"}
    fake_net.arp = {"192.0.2.10": MAC_A, "192.0.2.11": MAC_B}
    entry = _entry("auto")
    await _setup(hass, entry)

    async def update(**data):
        await hass.services.async_call(DOMAIN, "update_device", {"device": MAC_B, **data}, blocking=True)
        await hass.async_block_till_done()

    def source() -> str:
        return next(s for s in _node_states(hass).values() if s.attributes.get("mac") == MAC_B.upper()).attributes["source"]

    async def exported() -> dict:
        return (await hass.services.async_call(DOMAIN, "export_config", {}, blocking=True, return_response=True))["devices"]

    assert source() == "discovered"

    # The card's Edit form saved without a change sends an empty Managed by and no fields.
    await update(managed_by="", fields={})
    assert source() == "discovered"
    assert MAC_B not in await exported()

    # Set something, then clear all of it again.
    await update(name="Hall printer", managed_by="Office IT", fields={"Location": "Hall"}, sleepy=True)
    assert source() == "manual"
    await update(name="", managed_by="", fields={"Location": None}, sleepy=False)
    assert source() == "discovered"
    assert MAC_B not in await exported()

    # Placed by hand, then given back to automatic placement.
    await hass.services.async_call(DOMAIN, "assign_device", {"device": [MAC_B], "hub": "gateway"}, blocking=True)
    await hass.async_block_till_done()
    assert source() == "manual"
    await hass.services.async_call(DOMAIN, "reset_placement", {"device": [MAC_B]}, blocking=True)
    await hass.async_block_till_done()
    assert source() == "discovered"
    assert MAC_B not in await exported()

    # A discovered device someone chose to track keeps its entry, so it stays tracked if the mode changes to manual.
    await hass.services.async_call(DOMAIN, "track_device", {"mac": MAC_B}, blocking=True)
    await hass.async_block_till_done()
    await update(managed_by="", fields={})
    await hass.services.async_call(DOMAIN, "reset_placement", {"device": [MAC_B]}, blocking=True)
    await hass.async_block_till_done()
    assert MAC_B in await exported()

    # A device given only by hand (a pasted list) and never seen on the network keeps its entry too.
    await hass.services.async_call(DOMAIN, "import_client_list", {"hub": "gateway", "text": MAC_C}, blocking=True)
    await hass.async_block_till_done()
    await hass.services.async_call(DOMAIN, "reset_placement", {"device": [MAC_C]}, blocking=True)
    await hass.async_block_till_done()
    assert MAC_C in await exported()

    # A random MAC is only on the map because someone tracked it: its entry stays.
    await hass.services.async_call(DOMAIN, "track_device", {"mac": MAC_A}, blocking=True)
    await hass.async_block_till_done()
    await hass.services.async_call(DOMAIN, "update_device", {"device": MAC_A, "managed_by": "", "fields": {}}, blocking=True)
    await hass.async_block_till_done()
    assert MAC_A in await exported()


async def test_clearing_edits_in_manual_mode_keeps_the_device(hass: HomeAssistant, fake_net) -> None:
    """In manual mode a device's entry is what tracks it, so clearing its edits leaves it on the map."""
    fake_net.alive = {GATEWAY, "192.0.2.11"}
    fake_net.arp = {"192.0.2.11": MAC_B}
    entry = _entry("manual")
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "track_device", {"mac": MAC_B, "name": "Printer"}, blocking=True)
    await hass.services.async_call(DOMAIN, "update_device", {"device": MAC_B, "name": "", "managed_by": "", "fields": {}}, blocking=True)
    await hass.async_block_till_done()
    assert MAC_B in entry.options["devices"]
    assert any(s.attributes.get("mac") == MAC_B.upper() for s in _node_states(hass).values())
