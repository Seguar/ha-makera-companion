# Carvera Air (experimental)

Not tested on a real Air yet: everything here is read from the firmware source
and checked against the fake in `tools/fake_carvera.py`. Reports welcome.

## What the integration does with an Air

- Finds it by its beacon (`CARVERA_AIR_xxxxx`); the device is "Makera Carvera
  Air" and the entities are `<platform>.carvera_air_<key>`.
- The beacon has no machine state, so the status query is always on for an
  Air: one short TCP connection every 5 s during a job and every 10 s otherwise
  (options). The state, job tracking (start, tool changes, end, alarm), the
  status sensors and the Z zero / tool length log all come from it.
- It sends nothing but `?`. The controls, manual control, motion guard,
  camera and timelapse are built for the Z1 and stay off on an Air.
- While HA's connection is open (well under a second each poll) the beacon's
  busy flag is 1, so Carvera Controller may show the machine as busy for a
  moment. Whether the Air's Wi-Fi module serves HA next to a connected
  Carvera Controller is not known yet.


## Wire facts

**Discovery.** Once per second the Air broadcasts `name,ip,port,busy` to UDP
3333, for example `CARVERA_AIR_TEST,127.0.0.1,2222,0`. There is no state field.
Any TCP client makes busy `1`. The station and access point can each send a
beacon. Uploads pause both beacons and ordinary status handling.
[CarveraFirmware 6aeb500, src/modules/utils/wifi/WifiProvider.cpp:112–116,377–454](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/modules/utils/wifi/WifiProvider.cpp#L377-L454)
and [src/config2.default:449](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/config2.default#L449).

**Status only.** The status query is `?`, on one of two wires. Current
firmware (6aeb500) speaks frames on TCP 2222:
`86 68 | length BE16 | type | data | CRC BE16 | 55 AA`, length = data size
plus three, CRC16-CCITT from zero over length, type and data. The query is
`86 68 00 04 A1 3F 35 33 55 AA` and the reply has type `81` and includes the
line's LF.
[6aeb500, src/libs/PublicData.h:12–24](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/libs/PublicData.h#L12-L24)
and [WifiProvider.cpp:169–257,485–505](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/modules/utils/wifi/WifiProvider.cpp#L485-L505).
v1.0.3 (5295446) speaks plain text: the byte `?` anywhere in the stream gets a
`<...>\n` line back, and every other byte is buffered as console text.
[5295446, WifiProvider.cpp:127–159,267–269](https://github.com/MakeraInc/CarveraFirmware/blob/5295446/src/modules/utils/wifi/WifiProvider.cpp#L127-L159)

**How the integration finds the wire.** It sends a lone plain `?` first and
waits up to 3 s for a `<...>` line. Framed firmware skips bytes until a frame
header ([6aeb500, WifiProvider.cpp:169–193](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/modules/utils/wifi/WifiProvider.cpp#L169-L193)),
so the plain byte does nothing there. Only then does it send the `?` frame.
Going the other way round would leave the frame's other bytes in a v1.0.3
machine's console buffer, in front of the next command another client sends.
The wire that answered is stored and later polls send only that query; a plain
line in answer to a frame switches it to plain, and two failed polls in a row
make it look again. The
[community controller 50b3f02, carveracontroller/protocols/detector.py:11–14,32–59](https://github.com/Carvera-Community/Carvera_Controller/blob/50b3f02/carveracontroller/protocols/detector.py#L32-L59)
uses an `echo` command instead, which falls outside status-only polling.

**Line layout.** The five-axis CNC build reports fields in this order.
Brackets mark optional sections.

```text
<State|MPos:...|WPos:...|F:...|S:...|T:active,offset,target[|W:...][|L:...][|P:lines,percent,seconds][|O:...][|H:reason]|C:2,functions,inch,absolute>\n
```

Only Run and Home use live positions and feed. The other states use the last
milestone and zero current feed. Manual tool change has function bit 2 clear.
Current `S` is `rpm,target,factor,vacuum[,spindleTemp],powerTemp,0,0,extout`.
A missing power reading gives `0.0`. In v1.0.3 both temperatures were optional
and there were no trailing flags.
[6aeb500, src/libs/Kernel.cpp:256–489](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/libs/Kernel.cpp#L256-L489)
and [5295446, src/libs/Kernel.cpp:367–406](https://github.com/MakeraInc/CarveraFirmware/blob/5295446/src/libs/Kernel.cpp#L367-L406).

The [fake](../tools/fake_carvera.py) deliberately ignores the other transport's
query to exercise fallback. Both modes use the current layout by default.
Use `set_state("Idle", legacy=True, power_temp=None)` for the older layout.
[Status samples](../tests/data/carvera_air_status.txt) and
[beacons](../tests/data/carvera_air_beacons.txt) are synthetic.
