# Carvera Air

## Wire facts

**Discovery.** Once per second the Air broadcasts `name,ip,port,busy` to UDP
3333, for example `CARVERA_AIR_TEST,127.0.0.1,2222,0`. There is no state field.
Any TCP client makes busy `1`. The station and access point can each send a
beacon. Uploads pause both beacons and ordinary status handling.
[CarveraFirmware 6aeb500, src/modules/utils/wifi/WifiProvider.cpp:112–116,377–454](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/modules/utils/wifi/WifiProvider.cpp#L377-L454)
and [src/config2.default:449](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/config2.default#L449).

**Status only.** On TCP 2222 try `86 68 00 04 A1 3F 35 33 55 AA` first.
A framed response has type `81` and includes the line's LF. Frames are
`86 68 | length BE16 | type | data | CRC BE16 | 55 AA`. Length is data size
plus three. CRC16-CCITT starts at zero and covers length, type and data.
[6aeb500, src/libs/PublicData.h:12–24](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/libs/PublicData.h#L12-L24)
and [WifiProvider.cpp:169–257,485–505](https://github.com/MakeraInc/CarveraFirmware/blob/6aeb500/src/modules/utils/wifi/WifiProvider.cpp#L485-L505).

Accept a valid plain `<...>\n` reply even during this first probe. Legacy
[v1.0.3 (5295446), WifiProvider.cpp:127–159,267–269](https://github.com/MakeraInc/CarveraFirmware/blob/5295446/src/modules/utils/wifi/WifiProvider.cpp#L127-L159)
recognizes the embedded `?` and buffers other bytes. If neither reply arrives
within about 1.5 seconds, try a single plain `?` without a newline. Silence
alone cannot identify the protocol. This timeout is a client choice. The
[community controller 50b3f02, carveracontroller/protocols/detector.py:11–14,32–59](https://github.com/Carvera-Community/Carvera_Controller/blob/50b3f02/carveracontroller/protocols/detector.py#L32-L59)
uses an echo command, which falls outside status-only polling.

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
