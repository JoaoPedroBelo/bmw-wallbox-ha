# BMW Wallbox Integration - Developer Troubleshooting

## Enable Debug Logging

Add to `configuration.yaml`:

```yaml
logger:
  default: info
  logs:
    custom_components.bmw_wallbox: debug
    ocpp: debug
    websockets: debug
```

After adding, restart Home Assistant.

**Before you post a log:** `ocpp: debug` writes the raw OCPP messages. Remove the
`idToken` values (your RFID token or the car's MAC address) and serial numbers first.

### View Logs

**Home Assistant UI:**
Settings → System → Logs

**Command line (Docker):**
```bash
docker logs homeassistant -f | grep bmw_wallbox
```

**Command line (Core):**
```bash
tail -f /config/home-assistant.log | grep bmw_wallbox
```

---

## Quick Diagnostic Flowchart

```mermaid
flowchart TB
    Start([Problem Detected])
    
    Start --> Q1{Wallbox<br/>connecting?}
    Q1 -->|NO| SSL{SSL certs<br/>exist?}
    SSL -->|NO| FixSSL["Fix: Check cert paths<br/>/ssl/fullchain.pem<br/>/ssl/privkey.pem"]
    SSL -->|YES| Port{Port<br/>accessible?}
    Port -->|NO| FixPort["Fix: Check firewall<br/>Open port 9000"]
    Port -->|YES| URL{Wallbox OCPP<br/>URL correct?}
    URL -->|NO| FixURL["Fix: wss://HA_IP:9000/CPID"]
    URL -->|YES| CheckLogs["Check debug logs<br/>for SSL errors"]
    
    Q1 -->|YES| Q2{Entities<br/>updating?}
    Q2 -->|NO| CheckHB{Heartbeats<br/>in logs?}
    CheckHB -->|NO| Reconnect["Wallbox disconnected<br/>Wait for reconnect"]
    CheckHB -->|YES| CheckTE{TransactionEvents<br/>in logs?}
    CheckTE -->|NO| NeedTx["No transaction<br/>Start charging"]
    CheckTE -->|YES| CheckData["Check coordinator.data<br/>in Developer Tools"]
    
    Q2 -->|YES| Q3{Commands<br/>working?}
    Q3 -->|NO| CheckConn{charge_point<br/>exists?}
    CheckConn -->|NO| WaitConn["Wait for<br/>wallbox connection"]
    CheckConn -->|YES| CheckTx{transaction_id<br/>exists?}
    CheckTx -->|NO| NeedTx2["Start transaction<br/>before SetChargingProfile"]
    CheckTx -->|YES| CheckResp["Check command<br/>response status"]
    
    Q3 -->|YES| Success([Working!])
```

---

## Common Issues

### Issue: Entity Not Appearing in Home Assistant

**Symptoms:**
- Entity missing from entity list
- Device shows in devices but missing entities

**Causes & Solutions:**

1. **Entity not registered in `async_setup_entry()`**
   ```python
   # Check sensor.py (or appropriate platform file)
   async def async_setup_entry(...):
       async_add_entities([
           # Is your entity in this list?
           BMWWallboxNewSensor(coordinator, entry),  # ← Must be here
       ])
   ```

2. **Missing unique_id**
   ```python
   # Every entity needs a unique ID
   self._attr_unique_id = f"{entry.entry_id}_{SENSOR_SUFFIX}"
   ```

3. **Platform not registered in `__init__.py`**
   ```python
   # Check PLATFORMS list
   PLATFORMS: list[Platform] = [
       Platform.SENSOR,
       Platform.BINARY_SENSOR,
       # Is your platform type here?
   ]
   ```

4. **Exception during entity initialization**
   - Check logs for errors during setup
   - Entity `__init__` should not fail

---

### Issue: Coordinator Data Not Updating

**Symptoms:**
- Sensors show stale/old values
- New OCPP messages not reflected in entities

**Causes & Solutions:**

1. **Missing `async_set_updated_data()` call**
   ```python
   # In OCPP handler, after updating data:
   self.coordinator.data["power"] = new_value
   self.coordinator.async_set_updated_data(self.coordinator.data)  # ← Required!
   ```

2. **Entity not reading from coordinator.data**
   ```python
   # WRONG: Reading from instance variable
   return self._power
   
   # CORRECT: Reading from coordinator
   return self.coordinator.data.get("power")
   ```

3. **Wallbox not sending TransactionEvent**
   - Check if transaction is active
   - Verify wallbox is actually charging
   - Check OCPP debug logs for incoming messages

---

### Issue: OCPP Command Rejected

**Symptoms:**
- Log shows "Rejected" status
- Command has no effect on wallbox

**Causes & Solutions:**

```mermaid
flowchart TD
    Rejected([Command Rejected])
    
    Rejected --> Check1{Has<br/>transaction_id?}
    Check1 -->|NO| Fix1["SetChargingProfile requires<br/>active transaction!<br/>Start charging first"]
    Check1 -->|YES| Check2{Correct<br/>EVSE ID?}
    Check2 -->|NO| Fix2["Use evse_id=1<br/>for BMW wallbox"]
    Check2 -->|YES| Check3{Valid<br/>current limit?}
    Check3 -->|NO| Fix3["Limit must be 0-32A"]
    Check3 -->|YES| Check4{Correct<br/>wallbox state?}
    Check4 -->|YES| CheckLogs["Check detailed<br/>response in logs"]
```

1. **SetChargingProfile without transaction**
   ```python
   # SetChargingProfile requires active transaction
   if not self.current_transaction_id:
       _LOGGER.error("Cannot set profile - no transaction!")
       return False
   
   # Include transaction_id in profile
   profile = ChargingProfileType(
       ...
       transaction_id=self.current_transaction_id,  # ← Required!
   )
   ```

2. **Wrong EVSE ID**
   ```python
   # BMW wallbox typically uses evse_id=1
   call.SetChargingProfile(evse_id=1, ...)  # ← Check this
   ```

3. **Invalid current limit**
   - Value must be within wallbox limits (typically 0-32A)
   - Check wallbox capabilities

4. **Wallbox in wrong state**
   - Some commands only work in specific states
   - Check `connector_status` and `charging_state`

---

### Issue: SSL/WebSocket Connection Failed

**Symptoms:**
- Wallbox doesn't connect
- Log shows SSL errors
- "Failed to start OCPP server"

```mermaid
flowchart TD
    SSLError([SSL/Connection Error])
    
    SSLError --> CheckCert{Cert file<br/>exists?}
    CheckCert -->|NO| FixCert["Create/copy certificate<br/>to /ssl/fullchain.pem"]
    CheckCert -->|YES| CheckKey{Key file<br/>exists?}
    CheckKey -->|NO| FixKey["Create/copy key<br/>to /ssl/privkey.pem"]
    CheckKey -->|YES| CheckFormat{PEM<br/>format?}
    CheckFormat -->|NO| FixFormat["Convert to PEM format<br/>Check cert chain complete"]
    CheckFormat -->|YES| CheckPort{Port<br/>available?}
    CheckPort -->|NO| FixPort["Change port or<br/>stop conflicting service"]
    CheckPort -->|YES| CheckFW{Firewall<br/>open?}
    CheckFW -->|NO| FixFW["Open port 9000<br/>in firewall"]
    CheckFW -->|YES| CheckURL{Wallbox<br/>URL correct?}
    CheckURL -->|NO| FixURL["wss://HA_IP:9000/CPID"]
```

**Causes & Solutions:**

1. **Certificate file not found**
   ```python
   # Check paths exist
   if not os.path.isfile(data[CONF_SSL_CERT]):
       raise InvalidSSLCert(f"Not found: {data[CONF_SSL_CERT]}")
   ```
   
   **Solution:** Verify certificate paths in config:
   - Default: `/ssl/fullchain.pem`, `/ssl/privkey.pem`
   - Must be readable by Home Assistant

2. **Certificate format issues**
   - Must be PEM format
   - Check certificate chain is complete
   - Private key must match certificate

3. **Port already in use**
   ```
   Error: [Errno 98] Address already in use
   ```
   **Solution:** Change port in integration config or stop conflicting service

4. **Firewall blocking connection**
   - Ensure port 9000 (or configured port) is accessible
   - Check router/firewall rules
   - Wallbox must be able to reach Home Assistant IP

5. **Wrong OCPP URL on wallbox**
   ```
   Correct: wss://homeassistant-ip:9000/CHARGE_POINT_ID
   ```
   - Protocol must be `wss://` (secure WebSocket)
   - Port must match config
   - Path must be the charge point ID

---

### Issue: Limit changes don't apply mid-session (orphaned profile) — fixed in 1.8.0

**Symptoms:**
- You raise/lower `number.charging_current_limit` and the car keeps drawing the old current.
- Only a wallbox reboot restores control.

**Cause:** older versions installed a transaction-bound `TxProfile` (id 999). After
a mid-session `SuspendedEVSE`/connector-`Faulted` event the Delta firmware refuses
to clear or replace it, so the transaction is "orphaned" and every limit change is
silently rejected until reboot.

**Fix (1.8.0):** the integration now installs **only a `TxDefaultProfile`** (issue
#25) — nothing can get stuck to a transaction. If you are on an older version and
currently orphaned, reboot the wallbox once; from then on it will not recur.

**Diagnose:** `sensor.enforced_current_limit` shows what the box is really
enforcing (vs the requested `number`), and `binary_sensor.fault` surfaces a
connector fault and a `stuck_tx_profile` flag (with the reason as an attribute;
Home Assistant history gives the timeline).

---

### Issue: Every limit is rejected once the car starts drawing, until reboot (#14)

**Symptoms:**
- When a waiting car starts to draw (after a pause, or on its own later in the same
  session), every new limit is `Rejected` and the slider reverts. It lasts until the
  wallbox reboots or the session ends.
- No OCPP command recovers it (other ids, stack levels and profile purposes were
  all rejected in a live capture).

**Status:** not fixed. Seen on a real Delta Gen 4: a session that charges from the start
accepts every limit change, while one that resumes from a 0 A pause can accept the resume
and then reject every change once the car is charging. It was also seen with no pause at
all, when a car that was waiting started to draw on its own. Replacing the profile in place
(2.0.5) and not pushing a limit after a reconnect (2.1.1) did not remove this case.
Since 2.1.2 the first rejection in a session logs the profiles installed on the wallbox;
since 2.1.4 every ISO 15118 charging-needs negotiation is logged too, with how long before
the rejection the last one came.

**Workaround:** an automation that presses `button.reboot_wallbox` when the
enforced limit (`sensor.enforced_current_limit`) stays below the requested one for a
couple of minutes. If it happens, debug logs (`custom_components.bmw_wallbox: debug`,
`ocpp: debug`) covering the pause, the resume and the first rejection help most.

---

### Issue: Car stays capped below the accepted limit (ISO 15118 renegotiation)

**Symptoms:**
- A load-balancing automation raises the limit, the wallbox **accepts** every
  `SetChargingProfile`, and `GetCompositeSchedule` reports the new (higher) limit,
  but the car keeps drawing a lower current (seen around ~14–15 A).
- Lowering works; raising back up afterwards does not reach the car.
- The session opened with a `NotifyEVChargingNeeds` (EV max current reported, e.g. 32 A).

**Cause:** this is **not** the wallbox ignoring the profile and **not** an OCPP
problem — the wallbox applies and reports the new limit correctly. It is the
**ISO 15118-2** current negotiation between the wallbox and the car. After a large
and sustained downward change (for example 20 A → 12 A held for ~2 minutes), the
upward renegotiation does not propagate to the car, so it stays pinned at the lower
current even though every later profile is accepted. There is nothing the CSMS can
send over OCPP to push the car above what it is drawing.

**Workaround:** in the wallbox installer app, disable **"Allow charging with
ISO15118-2"**. The wallbox then falls back to **IEC 61851** (PWM duty-cycle control).
With ISO 15118-2 off, the session starts without `NotifyEVChargingNeeds` and the car
follows every limit up and down. A full overnight session with ~433 accepted
profiles tracked every change (20 A → 18.8 A, 18 A → 17.0 A, 15 A → 14.3 A,
14 A → 13.6 A) with zero rejections.

This only matters for setups that actively change the limit mid-session (load
balancing / dynamic charging). A static limit is unaffected.

---

### Issue: "Refused a connection from ..." in the log

The integration accepts one wallbox. The warning names the address and the id of the
client it refused, and why:

- **its id is not the Charge Point ID of this wallbox**: the first id that connects is
  remembered, and the configured Charge Point ID always wins over it. If you replaced the
  wallbox, or changed its id, remove the integration and add it again.
- **its address is not the allowed one**: correct or empty "Allowed address" in the
  integration options. Use the address shown in the warning: behind a proxy or Docker
  bridge it is not the wallbox's own.
- **the wallbox is already connected from another address**: accepted as soon as the old
  connection stops answering.

---

### Issue: Stuck Transaction / Cannot Start Charging

**Symptoms:**
- "Transaction already exists" error
- Start button doesn't work
- Wallbox shows connected but won't charge
- `RequestStartTransaction` rejected after stopping

```mermaid
flowchart TD
    Stuck([Cannot Start<br/>Charging])
    
    Stuck --> WasStop{Used<br/>RequestStop-<br/>Transaction?}
    WasStop -->|YES| OCPP["OCPP 'Finishing' state!<br/>Cannot restart with IdTag"]
    OCPP --> Recovery{Recovery<br/>Options}
    Recovery --> Opt1["Option 1: Unplug/replug cable"]
    Recovery --> Opt2["Option 2: Manual Reboot button"]
    Recovery --> Opt3["Option 3: Wait for auto-start"]
    
    WasStop -->|NO| CheckConn{Wallbox<br/>connected?}
    CheckConn -->|NO| WaitConn["Wait for<br/>wallbox connection"]
    CheckConn -->|YES| CheckCable{Cable<br/>plugged in?}
    CheckCable -->|NO| PlugCable["Plug in<br/>charging cable"]
    CheckCable -->|YES| ManualReboot["Press the Reboot button<br/>(async_reset_wallbox)"]
```

**Root Cause: OCPP "Finishing" State**

According to the OCPP standard, after `RequestStopTransaction`, the charger enters "Finishing" state. From this state, **it is not allowed to start a new transaction with an IdTag**. This is defined by the OCPP specification and affects all compliant chargers.

Source: [Teltonika Community Discussion](https://community.teltonika.lt/t/re-starting-charging-via-ocpp-fails/13750/2)

**Solutions:**

1. **Use SetChargingProfile instead of Stop (Recommended)**
   - This integration uses `SetChargingProfile(0A)` to pause
   - Transaction stays active, avoids Finishing state
   - Resume with `SetChargingProfile(32A)`
   
2. **Manual Recovery: Reboot the wallbox**
   - Start/pause/stop never reboot automatically - an automatic reboot is a
     sledgehammer, not a fix, and it fights the user's own recovery automations.
   - Press the Reboot button (or call `async_reset_wallbox()`); takes ~60 s and
     charging auto-starts after the reboot if the cable is plugged in.
   ```python
   await coordinator.async_reset_wallbox()
   # Wait ~60 seconds for reboot
   ```
   
4. **Manual Recovery: Unplug and replug cable**
   - Physically disconnect charging cable
   - Wait 10 seconds
   - Reconnect cable
   - New transaction should auto-start

**Prevention:**
- Always use the Stop button (which uses `SetChargingProfile(0A)`)
- Avoid directly calling `RequestStopTransaction`
- See `PATTERNS.md` for correct approach

---

### Issue: Command Timeout

**Symptoms:**
- "Command timed out" in logs
- Actions hang for 15 seconds then fail

**Causes & Solutions:**

1. **Wallbox not responding**
   - Check wallbox is powered on
   - Check network connectivity
   - Verify OCPP connection (heartbeat logs)

2. **WebSocket connection dropped**
   - Check `connected` status in coordinator
   - Look for WebSocket errors in logs
   - May need to wait for auto-reconnect

3. **Timeout too short**
   ```python
   # Default is 15 seconds
   response = await asyncio.wait_for(
       self.charge_point.call(...),
       timeout=15.0,  # Increase if needed
   )
   ```

---

### Issue: Import Errors

**Symptoms:**
- "ModuleNotFoundError" in logs
- Integration fails to load

**Causes & Solutions:**

1. **Missing dependency**
   ```json
   // Check manifest.json
   "requirements": [
       "ocpp>=0.20.0"  // Must be installed
   ]
   ```
   
   **Solution:** Restart Home Assistant to install dependencies

2. **Circular import**
   - Check import order
   - Use local imports if needed:
   ```python
   def some_function():
       from .coordinator import BMWWallboxCoordinator  # Local import
   ```

3. **Wrong import path**
   ```python
   # WRONG
   from bmw_wallbox.const import DOMAIN
   
   # CORRECT
   from .const import DOMAIN
   ```

---

## Debugging Techniques

### Print Coordinator Data

Add temporary logging to see all data:

```python
# In any entity or handler
import json

_LOGGER.debug("Coordinator data: %s", json.dumps(self.coordinator.data, default=str))
```

### Check OCPP Message Flow

Enable ocpp library logging:

```yaml
logger:
  logs:
    ocpp: debug
```

This shows all incoming/outgoing OCPP messages.

### Test OCPP Commands Manually

Create a simple script to test:

```python
import asyncio
from ocpp.v201 import call


async def test_command():
    # ... setup charge_point ...
    response = await charge_point.call(call.SetChargingProfile(...))
    print(f"Response: {response}")


asyncio.run(test_command())
```

### Verify Entity Registration

Check if entity is in Home Assistant:

```python
# In __init__.py after platform setup
_LOGGER.info("Registered entities: %s", [e.entity_id for e in hass.states.async_all()])
```

---

### Issue: SetChargingProfile(0A) Causes Transaction to End

**Symptoms:**
- Pressing Stop works, but can't restart
- Car shows charging stopped
- Transaction ID cleared

**Root Cause:**
When `SetChargingProfile(0A)` is sent, the car sees 0A available and stops requesting power. If the wallbox has `StopTxOnEVSideDisconnect` enabled (default), it ends the transaction automatically.

**Solution:**
On wallbox connect, the integration tries to set `StopTxOnEVSideDisconnect=false`. Check logs for:
```
🔧 Configuring wallbox for pause/resume support...
StopTxOnEVSideDisconnect configuration: Accepted
✅ Wallbox configured for pause/resume!
```

If this configuration fails, the car may still end sessions when paused.

---

## Common Error Messages

### "Wallbox not connected"

**Meaning:** `self.charge_point` is None

**Causes:**
- Wallbox hasn't connected yet
- WebSocket connection dropped
- SSL handshake failed

**Solution:** Check network, SSL config, wait for reconnection

---

### "No active charging session"

**Meaning:** `self.current_transaction_id` is None

**Causes:**
- No transaction started
- Transaction ended (cable unplugged)
- Transaction stuck on wallbox

**Solution:** Start new transaction with `async_start_charging()`

---

### "Failed to start OCPP server"

**Meaning:** WebSocket server failed to bind

**Causes:**
- Port in use
- SSL certificate issues
- Permission denied

**Solution:** Check port, certificates, permissions

---

### "SetChargingProfile rejected"

**Meaning:** Wallbox rejected the charging profile

**Causes:**
- No active transaction
- Invalid current value
- Wrong profile format

**Solution:** Ensure transaction exists, check current limits

---

## Getting Help

1. **Check existing logs** - Most issues visible in debug logs
2. **Review this documentation** - Patterns and anti-patterns
3. **Check Home Assistant logs** - Look for integration errors
4. **Verify OCPP messages** - Enable ocpp debug logging
5. **Test wallbox directly** - Use OCPP testing tools if available

---

## Quick Diagnostic Checklist

```mermaid
flowchart LR
    subgraph Checklist["🔍 Diagnostic Checklist"]
        C1["☐ Debug logging enabled?"]
        C2["☐ SSL certs exist & readable?"]
        C3["☐ Port accessible from wallbox?"]
        C4["☐ Wallbox OCPP URL correct?"]
        C5["☐ WebSocket connected? (heartbeats)"]
        C6["☐ Transaction active?"]
        C7["☐ Entity registered?"]
        C8["☐ Entity has unique_id?"]
        C9["☐ async_set_updated_data called?"]
    end
```

- [ ] Debug logging enabled?
- [ ] SSL certificates exist and readable?
- [ ] Port accessible from wallbox?
- [ ] Wallbox configured with correct OCPP URL?
- [ ] WebSocket connection established (check heartbeats)?
- [ ] Transaction active (for SetChargingProfile)?
- [ ] Entity registered in `async_setup_entry()`?
- [ ] Entity has unique_id?
- [ ] `async_set_updated_data()` called after data changes?
