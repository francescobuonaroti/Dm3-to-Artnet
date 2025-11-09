"""
Mixer DM3 -> Art-Net bridge

Reads MIDI messages (Control Change and Program Change) from a Yamaha DM3 mixer,
converts values following DM3 rules and sends Art-Net (ArtDmx) packets
toward a lighting console (e.g. dot2) or to the network broadcast address.

Main parameters: destination dot2 IP address, local network interface, debug mode and broadcast sending.

Mapping example: see `config_example.json`.
"""
# (Removed duplicated Italian docstring)

import argparse
import logging
import socket
import struct
import sys
import threading
import time
import json
import subprocess
import re
import ipaddress
import platform

try:
	import pyartnet
	_PYARTNET_AVAILABLE = True
except Exception:
	pyartnet = None
	_PYARTNET_AVAILABLE = False
# Note: pyartnet is optional. If unavailable or not initializable we will send raw ArtDmx UDP packets.
from typing import Dict, Optional


def list_ipv4_interfaces():
	"""Return a list of IPv4 interfaces found by parsing system network output.

	Works on Windows (ipconfig) and Unix/macOS (ifconfig). Each entry is a dict:
	{ 'name': str, 'ip': str, 'broadcast': Optional[str] }
	"""
	system = platform.system().lower()
	interfaces = []

	if system.startswith('win'):
		# Windows: use ipconfig
		try:
			out = subprocess.check_output(['ipconfig'], text=True, stderr=subprocess.DEVNULL)
		except Exception as e:
			raise RuntimeError(f"ipconfig failed: {e}")

		cur = None
		ip = None
		netmask = None
		for line in out.splitlines():
			line = line.strip()
			m_adapter = re.match(r'^(.*adapter )(.+):$', line)
			if m_adapter:
				cur = m_adapter.group(2)
				ip = None
				netmask = None
				continue
			if cur is None:
				continue
			m_ip = re.search(r'IPv4[^:]*:\s*(\d+\.\d+\.\d+\.\d+)', line)
			if m_ip:
				ip = m_ip.group(1)
				continue
			m_nm = re.search(r'Subnet Mask[^:]*:\s*(\d+\.\d+\.\d+\.\d+)', line)
			if m_nm:
				netmask = m_nm.group(1)
			if ip:
				if netmask:
					try:
						b = str(ipaddress.IPv4Network(f"{ip}/{netmask}", strict=False).broadcast_address)
					except Exception:
						b = None
				else:
					b = None
				interfaces.append({'name': cur, 'ip': ip, 'broadcast': b})
				ip = None
				netmask = None
	else:
		# Unix / macOS: use ifconfig
		try:
			out = subprocess.check_output(['ifconfig'], text=True, stderr=subprocess.DEVNULL)
		except Exception as e:
			raise RuntimeError(f"ifconfig failed: {e}")

		cur = None
		for line in out.splitlines():
			if line and not line.startswith('\t') and not line.startswith(' '):
				# new interface block
				cur = line.split(':', 1)[0]
			if cur is None:
				continue
			m = re.search(r'\sinet (\d+\.\d+\.\d+\.\d+)\b', line)
			if m:
				ip = m.group(1)
				# try to find broadcast
				mb = re.search(r'broadcast (\d+\.\d+\.\d+\.\d+)', line)
				if mb:
					b = mb.group(1)
				else:
					# try to compute from netmask
					nm = re.search(r'netmask (0x[0-9a-fA-F]+|\d+\.\d+\.\d+\.\d+)', line)
					if nm:
						netmask = nm.group(1)
						if netmask.startswith('0x'):
							try:
								nm_int = int(netmask, 16)
								netmask = socket.inet_ntoa(struct.pack('>I', nm_int))
							except Exception:
								netmask = None
						try:
							if netmask:
								b = str(ipaddress.IPv4Network(f"{ip}/{netmask}", strict=False).broadcast_address)
							else:
								b = None
						except Exception:
							b = None
					else:
						b = None

				interfaces.append({'name': cur, 'ip': ip, 'broadcast': b})

	# remove duplicates keeping first occurrence per interface name
	seen = set()
	result = []
	for i in interfaces:
		if i['name'] in seen:
			continue
		seen.add(i['name'])
		result.append(i)
	return result


def pick_interface(interfaces):
	"""Prompt user to pick an interface from list and return the selected dict."""
	print('\nSelect network interface to send broadcast:')
	for idx, it in enumerate(interfaces, start=1):
		print(f"{idx}) {it['name']:10}  IP={it['ip']:15}  broadcast={it['broadcast']}")

	while True:
		choice = input('\nEnter number or name (q to quit): ').strip()
		if not choice:
			continue
		if choice.lower() == 'q':
			sys.exit(0)
		if choice.isdigit():
			n = int(choice)
			if 1 <= n <= len(interfaces):
				return interfaces[n - 1]
			else:
				print('Number out of range, retry.')
				continue
		# try match name
		for it in interfaces:
			if choice == it['name']:
				return it
		print('Invalid choice, retry.')

# Note: mido is imported lazily inside MidiToArtNetBridge.start() to avoid import-time failures
# for environments that only need the pure utility functions (used by tests).


LOG = logging.getLogger("mixer2artnet")


def combine_10bit(msb: int, lsb: int) -> int:
	"""Combine two 7-bit CC values into a 10-bit parameter as used by DM3.

	Formula: value = msb*8 + floor(lsb/16)
	msb, lsb expected in 0..127. Returns 0..1023
	"""
	msb_clamped = max(0, min(127, int(msb)))
	lsb_clamped = max(0, min(127, int(lsb)))
	return msb_clamped * 8 + (lsb_clamped // 16)


def ch_on_from_cc(value: int) -> bool:
	"""DM3: received CC 0-63 -> Off, 64-127 -> On"""
	return int(value) >= 64


def scale_10bit_to_dmx(value10: int) -> int:
	"""Scale 0..1023 to 0..255 for DMX/Art-Net channel value."""
	v = max(0, min(1023, int(value10)))
	return int(round((v / 1023.0) * 255))


class ArtNetSender:
	"""Simple Art-Net (ArtDmx) sender using UDP. Tries to use `artnet` lib if present,
	otherwise sends raw ArtDmx packets.
	"""

	PORT = 6454

	def __init__(self, target_ip: str, interface: Optional[str] = None, broadcast: bool = False):
		self.target_ip = target_ip
		self.interface = interface
		self.broadcast = broadcast
		self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
		# bind to a specific interface IP if given
		if interface:
			self.sock.bind((interface, 0))
		if broadcast:
			self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
			LOG.info("Broadcast mode active: will send ArtDmx raw UDP to %s:%d", self.target_ip, self.PORT)

		# Try to set up pyartnet controller if available
		self.use_pyartnet = False
		self.controller = None
		if _PYARTNET_AVAILABLE and not self.broadcast:
			try:
				# try common constructor names
				for cname in ('ArtNetController', 'ArtNetClient', 'Controller', 'Client', 'ArtNetNode'):
					cls = getattr(pyartnet, cname, None)
					if cls:
						try:
							# many pyartnet implementations take host/port or node ip
							self.controller = cls(self.target_ip)
							# only enable if controller exposes a known send method
							if any(hasattr(self.controller, m) for m in ('send_dmx','dmx','send')):
								self.use_pyartnet = True
								LOG.info("pyartnet controller initialized using %s", cname)
								break
							else:
								self.controller = None
							break
						except Exception:
							# try next
							self.controller = None
							continue
			except Exception:
				self.controller = None
				self.use_pyartnet = False

		if not self.use_pyartnet and not self.broadcast:
			LOG.info("pyartnet not available or not compatible: falling back to raw ArtDmx UDP send to %s:%d", self.target_ip, self.PORT)

	def send_dmx(self, universe: int, data: bytes):
		"""Send an ArtDmx packet to target_ip for given universe (0-32767) and data bytes (<=512)."""
		if len(data) > 512:
			raise ValueError("DMX data length > 512")

		header = b'Art-Net' + b'\x00'
		OpDmx = 0x5000
		packet = bytearray()
		packet.extend(header)
		packet.extend(struct.pack('<H', OpDmx))
		# protocol version (high byte then low) - use 14
		packet.extend(struct.pack('>H', 14))
		# sequence, physical
		packet.extend(struct.pack('B', 0))
		packet.extend(struct.pack('B', 0))
		# universe (little endian)
		packet.extend(struct.pack('<H', int(universe)))
		# length high/low (big endian)
		packet.extend(struct.pack('>H', len(data)))
		packet.extend(data)


		# For broadcast mode or if pyartnet is unavailable/incompatible, send raw via UDP
		if self.broadcast or self.controller is None:
			try:
				# raw packet was prepared above as `packet`
				self.sock.sendto(bytes(packet), (self.target_ip, self.PORT))
				LOG.debug("Sent raw ArtDmx UDP to %s:%s universe=%s len=%s", self.target_ip, self.PORT, universe, len(data))
				return
			except Exception as e:
				LOG.error("Error sending raw ArtDmx packet: %s", e)
				raise

		try:
			if hasattr(self.controller, 'send_dmx'):
				self.controller.send_dmx(universe, data)
				LOG.debug("Sent via pyartnet.send_dmx: universe=%s len=%s", universe, len(data))
				return
			if hasattr(self.controller, 'dmx'):
				self.controller.dmx(universe, data)
				LOG.debug("Sent via pyartnet.dmx: universe=%s len=%s", universe, len(data))
				return
			if hasattr(self.controller, 'send'):
				self.controller.send(bytes(packet))
				LOG.debug("Sent via pyartnet.send (raw): universe=%s len=%s", universe, len(data))
				return
		except Exception as e:
			LOG.error("Error sending via pyartnet: %s", e)
			raise

		# No supported send method found
		raise RuntimeError('pyartnet installed but does not provide compatible methods to send DMX')


class MidiToArtNetBridge:
	def __init__(self, config: Dict, args):
		self.config = config
		self.args = args
		self.midi_in = None
		self.artnet = ArtNetSender(target_ip=args.dot2_ip or config.get('dot2_ip', '255.255.255.255'),
								   interface=args.interface,
								   broadcast=args.broadcast)
		# state for fader MSB/LSB pairs: map (channel, cc_msb) -> msb value
		self.msb_state: Dict[int, int] = {}
		# a small DMX universe buffer cache (universe -> 512-bytes bytearray)
		self.universes: Dict[int, bytearray] = {}

	def ensure_universe(self, universe: int):
		if universe not in self.universes:
			self.universes[universe] = bytearray([0] * 512)

	def handle_cc(self, msg):
		# msg.control, msg.value, msg.channel
		for mapping in self.config.get('mappings', []):
			if mapping.get('type') == 'switch' and mapping.get('cc') == msg.control:
				# CH ON behavior
				on = ch_on_from_cc(msg.value)
				dmx_val = 255 if on else 0
				uni = self.args.universe
				addr = mapping['address']
				self.ensure_universe(uni)
				self.universes[uni][addr - 1] = dmx_val
				self.artnet.send_dmx(uni, bytes(self.universes[uni]))
				LOG.info("Switch CC %s -> universe %s addr %s value %s", msg.control, uni, addr, dmx_val)

			if mapping.get('type') == 'fader' and mapping.get('cc_msb') == msg.control:
				# store MSB and wait for LSB updates (or update DMX on MSB change)
				key = (msg.channel, mapping['cc_msb'])
				self.msb_state[key] = msg.value
				# attempt combine with stored LSB if configured
				lsb_cc = mapping.get('cc_lsb')
				lsb_val = 0
				if lsb_cc is not None:
					# we don't have per-CC LSB state here; DM3 often sends MSB then LSB
					# try to read most recent LSB from the msb_state using key of lsb
					lsb_key = (msg.channel, lsb_cc)
					lsb_val = self.msb_state.get(lsb_key, 0)

				combined = combine_10bit(msg.value, lsb_val)
				dmx_val = scale_10bit_to_dmx(combined)
				uni = self.args.universe
				self.ensure_universe(uni)
				self.universes[uni][mapping['address'] - 1] = dmx_val
				self.artnet.send_dmx(uni, bytes(self.universes[uni]))
				LOG.info("Fader MSB CC %s -> uni %s addr %s DMX=%s (10bit=%s)", msg.control, uni, mapping['address'], dmx_val, combined)

			if mapping.get('type') == 'fader_lsb' and mapping.get('cc_lsb') == msg.control:
				# LSB update: find MSB mapping that pairs with this LSB
				# store LSB value in msb_state keyed by (channel, lsb_cc)
				key = (msg.channel, mapping['cc_lsb'])
				self.msb_state[key] = msg.value
				# find pairing entry by scanning mappings for fader where cc_lsb matches
				for m in self.config.get('mappings', []):
					if m.get('type') == 'fader' and m.get('cc_lsb') == msg.control:
						msb_key = (msg.channel, m['cc_msb'])
						msb_val = self.msb_state.get(msb_key, 0)
						combined = combine_10bit(msb_val, msg.value)
						dmx_val = scale_10bit_to_dmx(combined)
						uni = self.args.universe
						self.ensure_universe(uni)
						self.universes[uni][m['address'] - 1] = dmx_val
						self.artnet.send_dmx(uni, bytes(self.universes[uni]))
						LOG.info("Fader LSB CC %s -> uni %s addr %s DMX=%s (10bit=%s)", msg.control, uni, m['address'], dmx_val, combined)

	def handle_program_change(self, msg):
		# Filter by MIDI channel if requested
		if getattr(self.args, 'midi_channel', None) is not None and msg.channel != self.args.midi_channel:
			return
		LOG.info("Program Change received: program=%s channel=%s", msg.program, msg.channel)
		# For now, do nothing or optionally map to scene changes (could map to macros)

	def start(self, midi_device_name: Optional[str] = None):
		# Lazy import to avoid import-time dependency when only using functions/tests
		try:
			import mido
		except Exception:
			LOG.error("Missing 'mido' library (uses python-rtmidi as backend). Install with: pip install mido python-rtmidi")
			return

		# select MIDI input
		available = mido.get_input_names()
		LOG.debug("Available MIDI inputs: %s", available)
		if not available:
			LOG.error("No MIDI input devices available")
			return
		chosen = None
		if midi_device_name:
			for n in available:
				if midi_device_name in n:
					chosen = n
					break
			if not chosen:
				LOG.error("MIDI device '%s' not found. Available devices: %s", midi_device_name, available)
				return
		else:
			# pick first device that looks like 'DM3' or ask user to choose
			for n in available:
				if 'DM3' in n or 'DM-3' in n or 'Yamaha' in n:
					chosen = n
					break
			if not chosen:
				chosen = available[0]

		LOG.info("Opening MIDI input: %s", chosen)
		with mido.open_input(chosen) as inport:
			LOG.info("Listening for MIDI messages (press Ctrl-C to exit)...")
			try:
				for msg in inport:
					LOG.debug("MIDI msg: %s", msg)
					if msg.type == 'control_change':
						self.handle_cc(msg)
					elif msg.type == 'program_change':
						self.handle_program_change(msg)
			except KeyboardInterrupt:
				LOG.info("Interrupted by user")


def load_config(path: str) -> Dict:
	"""Load configuration from JSON.

	The program now expects a JSON config file. If the file cannot be parsed
	as JSON, a ValueError will be raised.
	"""
	with open(path, 'r', encoding='utf8') as f:
		return json.load(f)


def main():
	parser = argparse.ArgumentParser(description='Bridge DM3 MIDI -> Art-Net')
	parser.add_argument('--config', default='config_example.json', help='Path to JSON configuration file')
	parser.add_argument('--midi', help='Name (or substring) of MIDI input device to use')
	parser.add_argument('--dot2-ip', help='Destination console IP (e.g. dot2) or broadcast')
	parser.add_argument('--debug', action='store_true', help='Enable DEBUG logging')
	parser.add_argument('--interface', help='Local network interface IP to bind the socket')
	parser.add_argument('--broadcast', action='store_true', help='Send to broadcast address (sets SO_BROADCAST)')
	parser.add_argument('--universe', type=int, default=9, help='Art-Net universe to use for sending (default: 9)')
	args = parser.parse_args()

	logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

	cfg = load_config(args.config)
	# If no dot2 IP provided, list network interfaces and let user pick one.
	if not args.dot2_ip:
		try:
			interfaces = list_ipv4_interfaces()
		except Exception as e:
			LOG.error("Error retrieving network interfaces: %s", e)
			interfaces = []

		if not interfaces:
			LOG.error("No IPv4 interface found. Provide --dot2-ip manually.")
			sys.exit(1)

		choice = pick_interface(interfaces)
		# choice is a dict with name, ip, broadcast
		LOG.info("Selected interface %s IP=%s, broadcast=%s", choice['name'], choice['ip'], choice['broadcast'])
		args.dot2_ip = choice['broadcast']
		# if user didn't specify a local interface to bind, use the selected IP
		if not args.interface:
			args.interface = choice['ip']
		# send as broadcast
		args.broadcast = True
	# override dot2 ip if provided via CLI
	if args.dot2_ip:
		cfg['dot2_ip'] = args.dot2_ip

	bridge = MidiToArtNetBridge(cfg, args)
	bridge.start(midi_device_name=args.midi)


if __name__ == '__main__':
	main()

