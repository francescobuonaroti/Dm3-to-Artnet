# Mixer DM3 -> Art-Net bridge

Small Python bridge that reads MIDI messages (Control Change / Program Change) from a Yamaha DM3 mixer,
applies DM3 conversion rules for faders and buttons and sends Art-Net (ArtDmx) packets toward a lighting console (e.g. dot2)
or to the network broadcast address.

## Requirements
* Python 3.8+
* Dependencies: see `requirements.txt`

## Installation

```bash
python -m pip install -r requirements.txt
```

## Run example

```bash
python main.py --config config_example.json --dot2-ip 192.168.1.100 --interface 192.168.1.50
```

## Useful CLI options
* `--dot2-ip`: IP of the console (or `192.168.1.255` for broadcast, or use `--broadcast`)
* `--interface`: Local network interface IP to bind the UDP socket (helpful with multiple NICs)
* `--broadcast`: Enable SO_BROADCAST and allow using the broadcast address
* `--debug`: Enable verbose DEBUG logging

## Configuration
See `config_example.json` for a mapping example. Main keys:
* `dot2_ip`: Destination IP
* `mappings`: List of mapping entries

### Mapping types
* `switch`: uses `cc` (e.g. 20), `universe`, `address`.
* `fader`: uses `cc_msb` and optional `cc_lsb`, `universe`, `address`.
