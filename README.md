# bellows

[![Build](https://github.com/zigpy/bellows/actions/workflows/ci.yml/badge.svg?branch=dev)](https://github.com/zigpy/bellows/actions/workflows/ci.yml)
[![Coverage Status](https://codecov.io/gh/zigpy/bellows/branch/dev/graph/badge.svg?token=Y1994N9D74)](https://codecov.io/gh/zigpy/bellows)
[![PyPI](https://img.shields.io/pypi/v/bellows)](https://pypi.org/project/bellows/)

`bellows` is the [zigpy](https://github.com/zigpy/zigpy) radio library for Silicon Labs Zigbee adapters: EFR32 and the older EM35x ("Ember") chips running EmberZNet firmware. It talks to the adapter using EZSP (EmberZNet Serial Protocol).

Its main user is the [Zigbee Home Automation (ZHA)](https://www.home-assistant.io/integrations/zha/) integration in Home Assistant, which installs bellows automatically. Other Python projects can install it from PyPI and use it through zigpy's API.

```console
$ pip install bellows
```

## Hardware and firmware

The Home Assistant documentation lists [recommended and supported adapters](https://www.home-assistant.io/connectivity/zigbee/#zigbee-adapters), including older EZSP ones that are no longer recommended.

The adapter needs EmberZNet NCP (network co-processor) firmware that speaks EZSP over a serial port. Each EZSP version bellows supports, starting with version 4, has its own module in [`bellows/ezsp`](https://github.com/zigpy/bellows/tree/dev/bellows/ezsp). With any other version, bellows logs a warning and tries the latest one it supports, which may not work.

- [silabs-firmware-builder](https://github.com/NabuCasa/silabs-firmware-builder) builds the firmware for Home Assistant's own adapters and can be used to build firmware for others.
- [universal-silabs-flasher](https://github.com/NabuCasa/universal-silabs-flasher) flashes firmware to an adapter.
- The [zigpy wiki](https://github.com/zigpy/zigpy/wiki/Coordinator-Firmware-Updates) has flashing instructions for older adapters, including those that ship with firmware bellows can't use.

## Connecting to the adapter

In ZHA, these settings are part of the setup. Other applications set them in zigpy's `device` configuration:

- `path`: the serial port, preferably by its stable name (`/dev/serial/by-id/...`), or `socket://<host>:<port>` for an adapter on the network.
- `baudrate`: depends on the firmware, usually 115200, 460800 or 57600.
- `flow_control`: `hardware` or `software`, also depending on the firmware. Software flow control is used when it isn't set.

EZSP needs a stable connection, so reaching the adapter over Wi-Fi, a VPN or the internet is not recommended.

## Command-line interface

For network tasks, use [zigpy-cli](https://github.com/zigpy/zigpy-cli) instead of the `bellows` command. zigpy-cli supports all of zigpy's radio types, and its commands include network backup and restore, reading network information, forming a network, energy and network scans, permitting joins, changing the channel and packet capture.

The `bellows` command talks to an EZSP radio directly. It keeps EZSP-specific commands, such as reading and writing NCP configuration values (`bellows config`) and the mfglib test transmissions (`bellows tone`, `bellows stream`), and the device, ZDO and ZCL commands shown below. Its `backup`, `restore`, `scan` and `dump` commands only point to zigpy-cli now.

The `bellows` command defaults to 57600 baud and software flow control. For other firmware, use `--baudrate` and `--flow-control`, or set `EZSP_BAUDRATE` and `EZSP_FLOW_CONTROL`. Only `form`, `permit`, `permit-with-key`, `zdo` and `zcl` follow the flow control setting; the other commands that connect to the radio always use software flow control.

An example use of the `bellows` command:

```
$ export EZSP_DEVICE=/dev/ttyUSB1
$ bellows devices
Device:
  NWK: 0x1ee4
  IEEE: 00:0d:6f:00:05:7d:2d:34
  Endpoints:
    1: profile=0x104, device_type=None, clusters=[0, 1, 3, 32, 1026, 1280, 2821]
    2: profile=0xc2df, device_type=None, clusters=[0, 1, 3, 2821]
Device:
  NWK: 0x64a6
  IEEE: d0:52:a8:00:e0:be:00:05
  Endpoints:
    1: profile=0x104, device_type=None, clusters=[0]
    2: profile=0xfc01, device_type=None, clusters=[]
$ bellows zdo 00:0d:6f:00:05:7d:2d:34 get-endpoint 1
<SimpleDescriptor endpoint=1 profile=260 device_type=1026 device_version=0 input_clusters=[0, 1, 3, 32, 1026, 1280, 2821] output_clusters=[25]>
$ bellows zcl 00:0d:6f:00:05:7d:2d:34 1 1026 read-attribute 0
0=1806
```

### Network backup and restore

Use zigpy-cli's [network backup](https://github.com/zigpy/zigpy-cli#network-backup) and [network restore](https://github.com/zigpy/zigpy-cli#network-restore) commands. Restoring a backup onto a different adapter also writes the backup's IEEE address to the new adapter. Firmware that cannot rewrite that address can write it only once, so bellows then refuses the restore unless the backup was made with zigpy-cli's `backup --i-understand-i-can-update-eui64-only-once-and-i-still-want-to-do-it` option. If the address was already written once, or the firmware cannot write it at all, bellows refuses the restore even with that option: the adapter then needs firmware that can rewrite the address.

## Development

bellows needs Python 3.11 or newer. To set up a checkout and run the tests:

```console
$ pip install -e ".[testing]" pre-commit
$ pre-commit install
$ pytest
```

Pull requests go to the `dev` branch.

Silicon Labs documents the protocol in the [EZSP Reference Guide](https://docs.silabs.com/zigbee/latest/sisdk-ezsp-reference-guide/) and the [UART Gateway Protocol Reference](https://docs.silabs.com/zigbee/latest/uart-gateway-protocol-reference/) (ASH, the framing used on the serial port). For EmberZNet 7.x and older, see the previous EZSP Reference Guide, [UG100](https://www.silabs.com/documents/public/user-guides/ug100-ezsp-reference-guide.pdf).
