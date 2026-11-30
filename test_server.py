#!/usr/bin/env python3
"""
bbterm extension test server.

A small TCP server that speaks the bbterm protocol (ANSI subset + the ESC/
graphics extension) so the terminal's rendering and animation can be checked
by eye.  Only the Python standard library is needed.

    python test_server.py                 # listens on 127.0.0.1:2323
    python run.py localhost 2323          # in another shell

Pick a scene from the menu with the number keys.  Inside animated scenes:

    + / -   more / fewer sprites          [ / ]   lower / raise frame rate
    p       pause                         t       toggle trails (skip ESC/B)
    b       toggle back-pressure          r       redraw and re-store background
    arrows  move the smiley (bouncing scenes)
    q, Esc  back to the menu

The HUD on the bottom row shows the frame rate, the round-trip latency
(measured by appending ESC[6n to every frame and timing the client's cursor
report) and how many frames the client has not processed yet.
"""
import argparse
import colorsys
import math
import random
import select
import socket
import socketserver
import struct
import time
from collections import deque
from typing import Callable, List, Optional, Tuple

COLS, ROWS, CELL = 40, 25, 32
SCREEN_W, SCREEN_H = COLS * CELL, ROWS * CELL
MAX_X, MAX_Y = SCREEN_W - CELL, SCREEN_H - CELL   # client rejects cursors beyond these
ESC = b'\x1b'
PROTOCOL_VERSION = 1


# ---------------------------------------------------------------------------
# Protocol encoders
# ---------------------------------------------------------------------------

def slash(cmd: str, payload: bytes = b'') -> bytes:
	"""ESC / <cmd> <size:u16le> <payload>"""
	return ESC + b'/' + cmd.encode('ascii') + struct.pack('<H', len(payload)) + payload


def negotiate() -> bytes:
	return slash('V', struct.pack('<HHH', PROTOCOL_VERSION, SCREEN_W, SCREEN_H))


def move_to(x: float, y: float) -> bytes:
	x = min(max(int(x), 0), MAX_X)
	y = min(max(int(y), 0), MAX_Y)
	return slash('H', struct.pack('<HH', x, y))


def store_bg() -> bytes:
	return slash('A')


def load_bg() -> bytes:
	return slash('B')


def define_sprite(sprite_id: int, rgba: bytes) -> bytes:
	return slash('S', struct.pack('<H', sprite_id) + rgba)


def draw_sprite(sprite_id: int) -> bytes:
	return slash('D', struct.pack('<H', sprite_id))


def sprite_at(sprite_id: int, x: float, y: float) -> bytes:
	return move_to(x, y) + draw_sprite(sprite_id)


def csi(s: str) -> bytes:
	return ESC + b'[' + s.encode('ascii')


def goto(row: int, col: int) -> bytes:
	return csi(f'{row};{col}H')


def sgr(*codes: int) -> bytes:
	# One sequence per code: the client's SGR parser only sees the first and
	# last value of a multi-value sequence, and "bright" (1) does not carry
	# over between sequences, so use 90-97 / 100-107 for bright colours.
	return b''.join(csi(f'{c}m') for c in codes)


def text_at(row: int, col: int, s: str, fg: Optional[int] = None, bg: Optional[int] = None) -> bytes:
	codes = [0]
	if fg is not None:
		codes.append(fg)
	if bg is not None:
		codes.append(bg)
	return goto(row, col) + sgr(*codes) + s.encode('ascii')


def reset_screen() -> bytes:
	return sgr(0, 25) + csi('2J') + goto(1, 1)


def title(s: str) -> bytes:
	return text_at(1, 1, f' {s}'[:COLS].ljust(COLS), fg=97, bg=44)


# ---------------------------------------------------------------------------
# Procedural sprites (32x32 RGBA, row-major)
# ---------------------------------------------------------------------------

def _c(v: float) -> int:
	return 0 if v < 0 else 255 if v > 255 else int(v)


def render(fn: Callable[[float, float], Tuple[float, float, float, float]]) -> bytes:
	"""fn receives pixel-centre coordinates relative to the sprite centre."""
	out = bytearray()
	half = CELL / 2
	for y in range(CELL):
		for x in range(CELL):
			r, g, b, a = fn(x + 0.5 - half, y + 0.5 - half)
			out += bytes((_c(r), _c(g), _c(b), _c(a)))
	return bytes(out)


CLEAR = (0, 0, 0, 0)


def ball(color) -> bytes:
	cr, cg, cb = color

	def fn(x, y):
		a = (14.5 - math.hypot(x, y)) * 255
		if a <= 0:
			return CLEAR
		hl = math.hypot(x + 5, y + 5)
		shade = 0.35 + 0.65 * max(0.0, 1 - hl / 22)
		spec = max(0.0, 1 - hl / 5) * 200
		return cr * shade + spec, cg * shade + spec, cb * shade + spec, a
	return render(fn)


def star(color=(255, 210, 40)) -> bytes:
	cr, cg, cb = color

	def fn(x, y):
		d = math.hypot(x, y)
		ang = math.atan2(y, x) + math.pi / 2
		f = (ang * 5 / (2 * math.pi)) % 1.0
		edge = 6.5 + 8.5 * abs(f * 2 - 1) ** 1.6
		a = (edge - d) * 255
		if a <= 0:
			return CLEAR
		k = 1.0 - 0.45 * d / 15
		return cr * k + 40, cg * k + 20, cb * k, a
	return render(fn)


def smiley() -> bytes:
	def fn(x, y):
		d = math.hypot(x, y)
		a = (14.5 - d) * 255
		if a <= 0:
			return CLEAR
		if d > 13:
			return 140, 90, 0, a
		if math.hypot(x + 5, y + 4) < 2.5 or math.hypot(x - 5, y + 4) < 2.5:
			return 20, 20, 20, 255
		if y > 3 and abs(d - 8) < 1.3:
			return 20, 20, 20, 255
		k = 1.0 - 0.25 * d / 13
		return 255 * k, 220 * k, 30, 255
	return render(fn)


def ghost() -> bytes:
	"""Half-transparent body, opaque eyes: checks alpha blending."""
	def fn(x, y):
		body = (y < 0 and math.hypot(x, y) < 13) or (0 <= y < 13 and abs(x) < 13)
		if y > 9 and int((x + 16) / 5) % 2 == 0:
			body = False
		if not body:
			return CLEAR
		for ex in (-5, 5):
			if math.hypot(x - ex, y + 3) < 3.5:
				if math.hypot(x - ex - 1, y + 3) < 1.6:
					return 0, 0, 80, 255
				return 255, 255, 255, 255
		return 90, 170, 255, 130
	return render(fn)


def alpha_ramp() -> bytes:
	"""Hue varies top to bottom, alpha 0..255 left to right."""
	def fn(x, y):
		r, g, b = colorsys.hsv_to_rgb((y + 16) / 32, 1, 1)
		return r * 255, g * 255, b * 255, (x + 16) / 32 * 255
	return render(fn)


def brick() -> bytes:
	def fn(x, y):
		px, py = int(x + 16), int(y + 16)
		offset = 8 if (py // 8) % 2 else 0
		if py % 8 == 7 or (px + offset) % 16 == 15:
			return 95, 95, 95, 255
		n = ((px * 7 + py * 13) % 5) * 6
		return 160 + n, 60 + n // 2, 40, 255
	return render(fn)


def spinner(frame: int, frames: int) -> bytes:
	"""Four-bladed pinwheel; consecutive frames rotate by a quarter turn / frames."""
	step = (math.pi / 2) / frames

	def fn(x, y):
		d = math.hypot(x, y)
		a = (14.5 - d) * 255
		if a <= 0:
			return CLEAR
		if d < 3:
			return 240, 240, 240, 255
		ang = (math.atan2(y, x) - frame * step) % (2 * math.pi)
		if int(ang / (math.pi / 4)) % 2 == 0:
			k = 0.6 + 0.4 * d / 14
			return 255 * k, 120 * k, 20, a
		return 30, 30, 60, min(a, 90)
	return render(fn)


BALL_IDS = [1, 2, 3, 4, 5]
STAR, SMILEY, GHOST, RAMP, BRICK = 6, 7, 8, 9, 10
SPIN_BASE, SPIN_FRAMES = 20, 8
FRAG_STAR = 40


def build_sprites() -> List[Tuple[int, bytes]]:
	colors = [(230, 40, 40), (40, 200, 60), (50, 90, 240), (240, 220, 40), (210, 60, 220)]
	sprites = [(i, ball(c)) for i, c in zip(BALL_IDS, colors)]
	sprites += [(STAR, star()), (SMILEY, smiley()), (GHOST, ghost()),
	            (RAMP, alpha_ramp()), (BRICK, brick())]
	sprites += [(SPIN_BASE + k, spinner(k, SPIN_FRAMES)) for k in range(SPIN_FRAMES)]
	return sprites


SPRITES = build_sprites()
FRAG_STAR_DATA = star((60, 220, 240))


# ---------------------------------------------------------------------------
# Session: one connected terminal
# ---------------------------------------------------------------------------

class Disconnected(Exception):
	pass


class Session:
	def __init__(self, sock: socket.socket, log: Callable[[str], None]):
		self.sock = sock
		self.log = log
		self.inbuf = bytearray()
		self.keys: deque = deque()
		self.client_info: Optional[Tuple[int, int, int]] = None
		self.pending_cpr: deque = deque()   # send times of frames awaiting a cursor report
		self.latency: Optional[float] = None
		self.bytes_sent = 0

	# -- output -----------------------------------------------------------
	def send(self, data: bytes):
		try:
			self.sock.sendall(data)
		except OSError as e:
			raise Disconnected() from e
		self.bytes_sent += len(data)

	def send_slowly(self, data: bytes, chunk: int, delay: float):
		for i in range(0, len(data), chunk):
			self.send(data[i:i + chunk])
			time.sleep(delay)

	# -- input ------------------------------------------------------------
	def pump(self, timeout: float):
		"""Wait up to `timeout` seconds for input and parse whatever arrived."""
		r, _, _ = select.select([self.sock], [], [], max(timeout, 0))
		if not r:
			return
		try:
			data = self.sock.recv(4096)
		except OSError as e:
			raise Disconnected() from e
		if not data:
			raise Disconnected()
		self.inbuf += data
		self._parse()

	def _parse(self):
		buf = self.inbuf
		i = 0
		while i < len(buf):
			c = buf[i]
			if c == 27:
				if i + 1 >= len(buf):
					self.keys.append('ESC')      # lone Escape key
					i += 1
					continue
				kind = buf[i + 1]
				if kind == ord('/'):
					if len(buf) - i < 5:
						break
					size = buf[i + 3] | (buf[i + 4] << 8)
					if len(buf) - i < 5 + size:
						break
					payload = bytes(buf[i + 5:i + 5 + size])
					if chr(buf[i + 2]) == 'V' and size == 6:
						self.client_info = struct.unpack('<HHH', payload)
					i += 5 + size
				elif kind == ord('['):
					j = i + 2
					while j < len(buf) and not (0x40 <= buf[j] <= 0x7e):
						j += 1
					if j >= len(buf):
						break
					self._csi_reply(buf[i + 2:j].decode('ascii', 'replace'), chr(buf[j]))
					i = j + 1
				else:
					self.keys.append('ESC')
					i += 1
			elif c == 13:
				self.keys.append('ENTER')
				i += 1
			elif c == 0:
				i += 1
			elif c == 8:
				self.keys.append('BACKSPACE')
				i += 1
			else:
				self.keys.append(chr(c))
				i += 1
		del buf[:i]

	def _csi_reply(self, params: str, final: str):
		if final == 'R':                         # cursor position report
			if self.pending_cpr:
				self.latency = time.perf_counter() - self.pending_cpr.popleft()
		elif final in 'ABCD' and not params:
			self.keys.append({'A': 'UP', 'B': 'DOWN', 'C': 'RIGHT', 'D': 'LEFT'}[final])
		elif final == '~':
			names = {'2': 'INS', '3': 'DEL', '5': 'PGUP', '6': 'PGDN'}
			if params in names:
				self.keys.append(names[params])
		elif final in 'HF' and not params:
			self.keys.append('HOME' if final == 'H' else 'END')

	def next_key(self) -> Optional[str]:
		return self.keys.popleft() if self.keys else None

	def wait_key(self) -> str:
		while not self.keys:
			self.pump(0.25)
		return self.keys.popleft()

	def request_cpr(self) -> bytes:
		self.pending_cpr.append(time.perf_counter())
		return csi('6n')

	# -- setup ------------------------------------------------------------
	def handshake(self, timeout: float = 3.0) -> bool:
		self.client_info = None
		self.send(negotiate())
		end = time.perf_counter() + timeout
		while self.client_info is None and time.perf_counter() < end:
			self.pump(end - time.perf_counter())
		self.keys.clear()
		return self.client_info is not None

	def upload_sprites(self):
		self.send(b''.join(define_sprite(i, data) for i, data in SPRITES))


# ---------------------------------------------------------------------------
# Animation driver
# ---------------------------------------------------------------------------

class Animation:
	"""Base class for animated scenes.  Subclasses draw the background and frames."""
	name = 'Animation'
	help = ''

	def __init__(self, session: Session, fps: int = 30):
		self.s = session
		self.fps = fps
		self.paused = False
		self.trails = False
		self.backpressure = True
		self.t = 0.0

	def background(self) -> bytes:
		raise NotImplementedError

	def frame(self, dt: float) -> bytes:
		raise NotImplementedError

	def on_key(self, key: str):
		pass

	def status(self) -> str:
		return ''

	def setup_background(self):
		self.s.send(reset_screen() + self.background() + store_bg())

	def hud(self, frame_rate: float) -> bytes:
		lat = '--' if self.s.latency is None else f'{self.s.latency * 1000:.0f}'
		flags = ('P' if self.paused else '') + ('T' if self.trails else '') + ('B' if self.backpressure else '')
		line = f'{self.status()} {frame_rate:4.1f}/{self.fps}fps {lat}ms q{len(self.s.pending_cpr)} {flags}'
		return text_at(ROWS, 1, line[:COLS - 1].ljust(COLS - 1), fg=97, bg=40)

	def run(self):
		s = self.s
		s.pending_cpr.clear()
		s.latency = None
		self.setup_background()
		next_t = time.perf_counter()
		sent_times: deque = deque(maxlen=60)
		while True:
			now = time.perf_counter()
			if now >= next_t:
				in_flight = len(s.pending_cpr)
				if not (self.backpressure and in_flight > 2):
					dt = 0.0 if self.paused else 1.0 / self.fps
					self.t += dt
					body = self.frame(dt)
					prefix = b'' if self.trails else load_bg()
					sent_times.append(now)
					rate = (len(sent_times) - 1) / (sent_times[-1] - sent_times[0]) if len(sent_times) > 1 else 0.0
					# One write per frame keeps the restore + redraw together.
					s.send(prefix + body + self.hud(rate) + s.request_cpr())
				next_t += 1.0 / self.fps
				if next_t < now:
					next_t = now + 1.0 / self.fps
			s.pump(next_t - time.perf_counter())
			while True:
				key = s.next_key()
				if key is None:
					break
				if key in ('q', 'Q', 'ESC'):
					return
				if key == 'p':
					self.paused = not self.paused
				elif key == 't':
					self.trails = not self.trails
				elif key == 'b':
					self.backpressure = not self.backpressure
				elif key == 'r':
					self.setup_background()
				elif key == '[':
					self.fps = max(1, self.fps - 5 if self.fps > 5 else self.fps - 1)
				elif key == ']':
					self.fps = min(240, self.fps + 5)
				else:
					self.on_key(key)


def checkerboard(top: int, bottom: int, colors=(44, 40)) -> bytes:
	out = bytearray()
	for row in range(top, bottom + 1):
		out += goto(row, 1)
		for col in range(1, COLS + 1):
			if row == ROWS and col == COLS:
				break                       # writing the last cell would scroll the screen
			out += sgr(colors[((row // 2) + (col // 2)) % 2]) + b' '
	return bytes(out) + sgr(0)


def brick_row(row: int) -> bytes:
	y = (row - 1) * CELL
	return b''.join(sprite_at(BRICK, col * CELL, y) for col in range(COLS))


class Bouncing(Animation):
	name = 'Bouncing sprites'
	help = '+/- arrows t b p [ ]'

	def __init__(self, session: Session, count: int = 12, fps: int = 30, title_text: str = None):
		super().__init__(session, fps)
		if title_text:
			self.name = title_text
		self.top, self.bottom = 2 * CELL, (ROWS - 2) * CELL - CELL   # stay between the brick rows
		self.balls: List[list] = []
		self.rng = random.Random(1234)
		self.set_count(count)
		self.player = [SCREEN_W / 2, SCREEN_H / 2]

	def set_count(self, n: int):
		n = max(0, min(n, 2000))
		while len(self.balls) < n:
			speed = self.rng.uniform(120, 360)
			ang = self.rng.uniform(0, 2 * math.pi)
			sprite = self.rng.choice(BALL_IDS + [STAR, GHOST, SPIN_BASE])
			self.balls.append([self.rng.uniform(0, MAX_X), self.rng.uniform(self.top, self.bottom),
			                   math.cos(ang) * speed, math.sin(ang) * speed, sprite])
		del self.balls[n:]

	def background(self) -> bytes:
		return (title(f'{self.name}: {self.help}')
		        + brick_row(2) + checkerboard(3, ROWS - 2) + brick_row(ROWS - 1))

	def frame(self, dt: float) -> bytes:
		out = bytearray()
		for b in self.balls:
			b[0] += b[2] * dt
			b[1] += b[3] * dt
			if b[0] < 0 or b[0] > MAX_X:
				b[2] = -b[2]
				b[0] = min(max(b[0], 0), MAX_X)
			if b[1] < self.top or b[1] > self.bottom:
				b[3] = -b[3]
				b[1] = min(max(b[1], self.top), self.bottom)
			sprite = b[4]
			if sprite == SPIN_BASE:
				sprite += int(self.t * 16) % SPIN_FRAMES
			out += sprite_at(sprite, b[0], b[1])
		out += sprite_at(SMILEY, *self.player)
		return bytes(out)

	def on_key(self, key: str):
		step = 8
		if key in ('+', '='):
			self.set_count(len(self.balls) + (10 if len(self.balls) >= 20 else 1))
		elif key in ('-', '_'):
			self.set_count(len(self.balls) - (10 if len(self.balls) > 20 else 1))
		elif key == 'UP':
			self.player[1] = max(self.top, self.player[1] - step)
		elif key == 'DOWN':
			self.player[1] = min(self.bottom, self.player[1] + step)
		elif key == 'LEFT':
			self.player[0] = max(0, self.player[0] - step)
		elif key == 'RIGHT':
			self.player[0] = min(MAX_X, self.player[0] + step)

	def status(self) -> str:
		return f'{len(self.balls) + 1}spr'


class FrameAnimation(Animation):
	name = 'Frame animation'
	help = 't trails p [ ]'

	def background(self) -> bytes:
		rng = random.Random(7)
		out = bytearray(title(f'{self.name}: {self.help}'))
		out += checkerboard(2, ROWS - 2, colors=(40, 40))
		for _ in range(70):
			row, col = rng.randint(2, ROWS - 3), rng.randint(1, COLS)
			out += text_at(row, col, rng.choice('.*+'), fg=rng.choice([37, 97, 93, 96]))
		out += brick_row(ROWS - 1)
		out += text_at(ROWS - 2, 2, 'spinners: 2..32 fps frame rates', fg=90)
		return bytes(out)

	def frame(self, dt: float) -> bytes:
		t = self.t
		out = bytearray()
		# Spinners cycling through their frames at different rates (last one reversed).
		for i, rate in enumerate([2, 4, 8, 16, 32]):
			k = int(t * rate) % SPIN_FRAMES
			if i == 4:
				k = SPIN_FRAMES - 1 - k
			out += sprite_at(SPIN_BASE + k, 96 + i * 256, 2 * CELL + 8)
		# A snake of balls on a Lissajous path.
		for i in range(14):
			ph = t * 1.4 - i * 0.22
			x = SCREEN_W / 2 - CELL / 2 + 540 * math.sin(ph * 0.7)
			y = 420 + 200 * math.sin(ph * 1.3)
			out += sprite_at(BALL_IDS[i % len(BALL_IDS)], x, y)
		# Orbiting star and ghost (ghost is half transparent: background must show through).
		out += sprite_at(STAR, SCREEN_W / 2 - 16 + 300 * math.cos(t), 400 + 220 * math.sin(t))
		out += sprite_at(GHOST, SCREEN_W / 2 - 16 + 300 * math.cos(t + math.pi), 400 + 220 * math.sin(t + math.pi))
		return bytes(out)

	def status(self) -> str:
		return f't={self.t:5.1f}'


# ---------------------------------------------------------------------------
# Static scenes
# ---------------------------------------------------------------------------

def press_any_key(s: Session, row: int = ROWS - 1):
	s.send(text_at(row, 1, 'Press any key to return to the menu', fg=93))
	s.wait_key()


def scene_text(s: Session):
	out = bytearray(reset_screen() + title('Text & ANSI colours'))
	names = ['blk', 'red', 'grn', 'yel', 'blu', 'mag', 'cyn', 'wht']
	out += text_at(3, 1, 'Background 40-47 / bright 100-107:')
	for i in range(8):
		out += text_at(4, 1 + i * 5, f' {names[i]} ', fg=97, bg=40 + i)
		out += text_at(5, 1 + i * 5, f' {names[i]} ', fg=30, bg=100 + i)
	out += text_at(7, 1, 'Foreground 30-37 / bright 90-97:')
	for i in range(8):
		out += text_at(8, 1 + i * 5, names[i], fg=30 + i, bg=47 if i == 0 else None)
		out += text_at(9, 1 + i * 5, names[i], fg=90 + i)
	out += goto(10, 1) + csi('1;31m') + b'ESC[1;31m bold red (2 values)'
	out += text_at(12, 1, 'Cursor save/restore:')
	out += goto(13, 3) + csi('s') + text_at(14, 20, 'written elsewhere', fg=96)
	out += sgr(0, 92) + csi('u') + b'<- restored here'
	out += text_at(15, 1, 'Relative moves:', fg=None)
	out += goto(16, 1) + b'A' + csi('5C') + b'B' + csi('1B') + b'C' + csi('3D') + b'D' + csi('1A') + csi('5C') + b'E'
	out += text_at(18, 1, 'CR returns to column 1 of next line:')
	out += goto(19, 5) + sgr(0, 93) + b'first\rsecond'
	out += sgr(0, 95) + move_to(48, 21 * CELL - 16) + b'Text at pixel (48, 656) via ESC/H'
	s.send(bytes(out))
	press_any_key(s)


def scene_gallery(s: Session):
	out = bytearray(reset_screen() + title('Sprite gallery & alpha'))
	# Striped background so transparency is visible.
	for row in range(3, 14):
		out += text_at(row, 1, ('#=' * 20)[:COLS], fg=90 + (row % 7), bg=40 + (row % 8))
	labelled = [(i, f'ball{n + 1}') for n, i in enumerate(BALL_IDS)] + \
	           [(STAR, 'star'), (SMILEY, 'smile'), (GHOST, 'ghost'), (RAMP, 'ramp'), (BRICK, 'brick')]
	for n, (sid, label) in enumerate(labelled):
		col = 1 + (n % 5) * 8
		row = 4 + (n // 5) * 4
		out += sprite_at(sid, (col + 2) * CELL, (row - 1) * CELL)
		out += text_at(row + 1, col + 1, label, fg=97, bg=40)
	out += text_at(12, 1, ' spinner frames 0..7 ', fg=97, bg=40)
	for k in range(SPIN_FRAMES):
		out += sprite_at(SPIN_BASE + k, (22 + k * 2) * CELL, 11 * CELL)
	# Pixel positioning: staircase of balls 1 px apart vertically, 33 px horizontally.
	out += text_at(15, 1, 'Pixel staircase (dx=33, dy=2):')
	for k in range(36):
		out += sprite_at(BALL_IDS[k % 5], k * 33, 16 * CELL + k * 2)
	# Overlap: alpha compositing of overlapping half-transparent sprites.
	out += text_at(21, 1, 'Overlapping ghosts:')
	for k in range(6):
		out += sprite_at(GHOST, 22 * CELL + k * 14, 20 * CELL + (k % 2) * 10)
	s.send(bytes(out))
	press_any_key(s, ROWS)


def scene_robustness(s: Session):
	X = 38 * CELL
	s.send(reset_screen() + title('Protocol robustness'))
	row = 3

	def step(label: str, expect: str):
		nonlocal row
		s.send(text_at(row, 1, label, fg=97) + text_at(row + 1, 2, expect, fg=90))
		y = (row - 1) * CELL
		row += 2
		return y

	y = step('1. Sprite upload in 97-byte chunks', 'Expect: cyan star ->')
	s.send_slowly(define_sprite(FRAG_STAR, FRAG_STAR_DATA), 97, 0.01)
	s.send(sprite_at(FRAG_STAR, X, y))

	y = step('2. Draw command sent byte-by-byte', 'Expect: red ball ->')
	s.send_slowly(sprite_at(BALL_IDS[0], X, y), 1, 0.04)

	y = step('3. Unknown ESC/Z, 8-byte payload', 'Expect: OK (not GARBAGE) ->')
	s.send(goto(y // CELL + 1, 38) + sgr(0, 92) + slash('Z', b'GARBAGE!') + b'OK')

	y = step('4. Draw undefined sprite 999', 'Expect: nothing ->')
	s.send(sprite_at(999, X, y))

	y = step('5. Bad-size redefine of sprite 1', 'Expect: red ball unchanged ->')
	s.send(slash('S', struct.pack('<H', BALL_IDS[0]) + bytes(100)) + sprite_at(BALL_IDS[0], X, y))

	y = step('6. ESC/H to (5000,5000) then draw', 'Expect: green ball (cursor kept) ->')
	s.send(move_to(X, y) + slash('H', struct.pack('<HH', 5000, 5000)) + draw_sprite(BALL_IDS[1]))

	y = step('7. 40 draws in a single write', 'Expect: full row of sprites below')
	s.send(b''.join(sprite_at(SPIN_BASE + k % SPIN_FRAMES, k * CELL, y + 2 * CELL) for k in range(COLS)))
	row += 1

	y = step('8. Re-negotiate (ESC/V)', '')
	ok = s.handshake(2.0)
	reply = f'reply: v{s.client_info[0]} {s.client_info[1]}x{s.client_info[2]}' if ok else 'NO REPLY'
	s.send(text_at(row - 1, 2, reply, fg=92 if ok else 91))
	press_any_key(s, ROWS)


# ---------------------------------------------------------------------------
# Menu
# ---------------------------------------------------------------------------

def scene_bouncing(s: Session):
	Bouncing(s).run()


def scene_frames(s: Session):
	FrameAnimation(s).run()


def scene_stress(s: Session):
	Bouncing(s, count=300, fps=60, title_text='Stress').run()


SCENES = [
	('Text & ANSI colours', scene_text),
	('Sprite gallery & alpha', scene_gallery),
	('Bouncing sprites (ESC/A + ESC/B)', scene_bouncing),
	('Frame animation & trails', scene_frames),
	('Protocol robustness', scene_robustness),
	('Stress: 300 sprites @ 60 fps', scene_stress),
]


def draw_menu(s: Session):
	out = bytearray(reset_screen() + title('bbterm extension test server'))
	if s.client_info:
		v, w, h = s.client_info
		out += text_at(3, 2, f'Client: protocol v{v}, {w}x{h} px', fg=92)
	else:
		out += text_at(3, 2, 'Client did not answer ESC/V!', fg=91)
	for n, (label, _) in enumerate(SCENES, 1):
		out += text_at(4 + n * 2, 3, f'{n}', fg=93) + text_at(4 + n * 2, 6, label)
	out += text_at(6 + len(SCENES) * 2, 3, 'Q', fg=93) + text_at(6 + len(SCENES) * 2, 6, 'Disconnect')
	out += text_at(ROWS - 3, 2, 'In animations: q back, p pause,', fg=90)
	out += text_at(ROWS - 2, 2, '+/- sprites, [/] fps, t trails', fg=90)
	s.send(bytes(out))


def serve_session(s: Session, start_scene: Optional[int]):
	s.send(reset_screen() + text_at(1, 1, 'Negotiating...'))
	ok = s.handshake()
	s.log(f'negotiation: {s.client_info}' if ok else 'negotiation: no reply')
	s.upload_sprites()
	pending = start_scene
	while True:
		if pending is None:
			draw_menu(s)
			key = s.wait_key()
			if key in ('q', 'Q'):
				s.send(reset_screen() + text_at(1, 1, 'Bye.'))
				return
			if not (key.isdigit() and 1 <= int(key) <= len(SCENES)):
				continue
			pending = int(key)
		label, fn = SCENES[pending - 1]
		s.log(f'scene {pending}: {label}')
		fn(s)
		pending = None


def close_gracefully(sock: socket.socket):
	"""Send FIN and drain late input (e.g. cursor reports) so Windows does not reset the connection."""
	try:
		sock.shutdown(socket.SHUT_WR)
		end = time.perf_counter() + 1.0
		while time.perf_counter() < end:
			r, _, _ = select.select([sock], [], [], 0.1)
			if r and not sock.recv(4096):
				break
	except OSError:
		pass


class Handler(socketserver.BaseRequestHandler):
	start_scene: Optional[int] = None

	def handle(self):
		peer = '%s:%d' % self.client_address[:2]

		def log(msg):
			print(f'[{peer}] {msg}', flush=True)

		log('connected')
		session = Session(self.request, log)
		try:
			serve_session(session, self.start_scene)
		except Disconnected:
			pass
		finally:
			close_gracefully(self.request)
		log(f'disconnected ({session.bytes_sent / 1024:.0f} KiB sent)')


class Server(socketserver.ThreadingTCPServer):
	allow_reuse_address = True
	daemon_threads = True


def main():
	parser = argparse.ArgumentParser(description='Test server for bbterm graphics extensions')
	parser.add_argument('--host', default='127.0.0.1', help='address to bind (default 127.0.0.1)')
	parser.add_argument('--port', type=int, default=2323, help='port to listen on (default 2323)')
	parser.add_argument('--scene', type=int, choices=range(1, len(SCENES) + 1),
	                    help='start this scene right after connecting')
	args = parser.parse_args()
	Handler.start_scene = args.scene
	with Server((args.host, args.port), Handler) as server:
		print(f'bbterm test server on {args.host}:{args.port}; connect with: python run.py {args.host} {args.port}')
		for n, (label, _) in enumerate(SCENES, 1):
			print(f'  {n}. {label}')
		try:
			server.serve_forever()
		except KeyboardInterrupt:
			pass


if __name__ == '__main__':
	main()
