import socket
import time
from .debug_utils import diagnostic_dump, diag

class TelnetClient:
	def __init__(self, host: str, port: int):
		self._address = host, port
		self._terminating = False
		self._connected = False
		self.closed = False
		self._buffer = bytearray()
		self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		self._socket.settimeout(5.0)  # for connection
		diagnostic_dump(None)

	def connect(self):
		try:
			self._socket.connect(self._address)
			self._socket.setblocking(False)
			return True
		except TimeoutError:
			return False
		except ConnectionRefusedError:
			return False

	def write(self, data: bytes):
		if self.closed:
			return
		i = 0
		n = len(data)
		try:
			while i < n:  # socket is non-blocking. Loop until everything is sent
				try:
					i += self._socket.send(data[i:n])
				except BlockingIOError:
					pass
				if i < n:
					time.sleep(0.01)  # For low volume data, this should never happen
		except OSError:
			self._close()

	def read(self, size: int) -> bytes:
		# Return what's available
		if self.closed:
			return bytes()
		try:
			data = self._socket.recv(size)
		except BlockingIOError:
			return bytes()
		except OSError:  # reset / aborted by the server
			self._close()
			return bytes()
		if not data:  # orderly shutdown by the server
			self._close()
			return bytes()
		diagnostic_dump(data)
		return data

	def _close(self):
		if not self.closed:
			self.closed = True
			diag("Connection closed")
			try:
				self._socket.close()
			except OSError:
				pass
