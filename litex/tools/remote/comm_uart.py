#
# This file is part of LiteX.
#
# Copyright (c) 2015-2020 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import time
import serial
import struct

from litex.tools.remote.csr_builder import CSRBuilder

# Constants ----------------------------------------------------------------------------------------

CMD_WRITE_BURST_INCR  = 0x01
CMD_READ_BURST_INCR   = 0x02
CMD_WRITE_BURST_FIXED = 0x03
CMD_READ_BURST_FIXED  = 0x04

UARTBONE_MAX_BURST_LENGTH     = 255
UARTBONE_WRITE_TIMEOUT        = 0.100
UARTBONE_WRITE_TIMEOUT_MARGIN = 0.5
UARTBONE_READ_TIMEOUT_MARGIN  = 0.9
UARTBONE_READ_TIMEOUT         = 2.0  # Seconds without any received byte before a read fails.
UARTBONE_PORT_POLL            = 0.05 # Serial port read timeout (polling period).

# CommUART -----------------------------------------------------------------------------------------

class CommUART(CSRBuilder):
    def __init__(self, port, baudrate=115200, csr_csv=None, debug=False, addr_width=32,
        timeout=UARTBONE_READ_TIMEOUT):
        CSRBuilder.__init__(self, comm=self, csr_csv=csr_csv)
        self.baudrate   = int(float(baudrate))
        self.debug      = debug
        self.addr_bytes = addr_width // 8
        self.timeout    = float(timeout)
        self.max_write_burst_length = self._get_max_write_burst_length(
            baudrate   = self.baudrate,
            addr_bytes = self.addr_bytes,
        )
        self.max_read_burst_length = self._get_max_read_burst_length(
            baudrate   = self.baudrate,
            addr_bytes = self.addr_bytes,
        )
        # Polling read timeout: a lost response must not block the caller (and litex_server) forever.
        self.port = serial.serial_for_url(port, self.baudrate, timeout=UARTBONE_PORT_POLL)

    @staticmethod
    def _get_max_burst_length(baudrate, addr_bytes, margin):
        if baudrate <= 0:
            raise ValueError("baudrate must be greater than 0.")
        # UARTBone's gateware timeout is 100ms while outside RECEIVE-CMD.
        # Only use a part (margin) of that budget for serial transmission.
        timeout    = UARTBONE_WRITE_TIMEOUT*margin
        bytes_time = 10/baudrate # 1 start bit + 8 data bits + 1 stop bit.
        max_bytes  = int(timeout/bytes_time)
        max_words  = (max_bytes - (2 + addr_bytes)) // 4
        return max(1, min(UARTBONE_MAX_BURST_LENGTH, max_words))

    @staticmethod
    def _get_max_write_burst_length(baudrate, addr_bytes):
        # Leave half of the budget for Wishbone accesses and host/USB adapter jitter.
        return CommUART._get_max_burst_length(baudrate, addr_bytes, UARTBONE_WRITE_TIMEOUT_MARGIN)

    @staticmethod
    def _get_max_read_burst_length(baudrate, addr_bytes):
        # The datas are sent by the gateware (no host jitter): only leave margin for the command and
        # the Wishbone accesses.
        return CommUART._get_max_burst_length(baudrate, addr_bytes, UARTBONE_READ_TIMEOUT_MARGIN)

    def open(self):
        if hasattr(self, "port"):
            return
        self.port.open()

    def close(self):
        if not hasattr(self, "port"):
            return
        self.port.close()
        del self.port

    def _read(self, length):
        r     = bytes()
        start = time.time()
        while len(r) < length:
            chunk = self.port.read(length - len(r))
            if chunk:
                r    += chunk
                start = time.time()
            elif (time.time() - start) > self.timeout:
                self._resync()
                raise TimeoutError(f"UART read timeout ({len(r)}/{length} bytes received).")
        return r

    def _resync(self):
        # Let UARTBone's gateware timeout (100ms outside RECEIVE-CMD) bring it back to RECEIVE-CMD,
        # then drop any late response bytes so the next command starts aligned.
        time.sleep(2*UARTBONE_WRITE_TIMEOUT)
        self.port.reset_input_buffer()

    def _write(self, data):
        remaining = len(data)
        pos = 0
        while remaining:
            written = self.port.write(data[pos:])
            remaining -= written
            pos += written

    def _flush(self):
        if self.port.inWaiting() > 0:
            self.port.read(self.port.inWaiting())

    def read(self, addr, length=None, burst="incr"):
        self._flush()
        data       = []
        length_int = 1 if length is None else length
        cmd        = {
            "incr" : CMD_READ_BURST_INCR,
            "fixed": CMD_READ_BURST_FIXED,
        }[burst]
        raw    = bytes()
        offset = 0
        while offset < length_int:
            size       = min(length_int - offset, self.max_read_burst_length)
            burst_addr = addr//4 + (offset if burst == "incr" else 0)
            self._write([cmd, size])
            self._write(list((burst_addr).to_bytes(self.addr_bytes, byteorder="big")))
            raw    += self._read(4*size)
            offset += size
        for i in range(length_int):
            value = int.from_bytes(raw[4*i:4*(i + 1)], "big")
            if self.debug:
                print("read 0x{:08x} @ 0x{:08x}".format(value, addr + 4*i))
            if length is None:
                return value
            data.append(value)
        return data

    def write(self, addr, data, burst="incr"):
        self._flush()
        data   = data if isinstance(data, list) else [data]
        length = len(data)
        offset = 0
        incr   = burst == "incr"
        cmd = {
            "incr" : CMD_WRITE_BURST_INCR,
            "fixed": CMD_WRITE_BURST_FIXED,
        }[burst]
        while length:
            size       = min(length, self.max_write_burst_length)
            burst_addr = addr//4 + incr*offset
            self._write([cmd, size])
            self._write(list((burst_addr).to_bytes(self.addr_bytes, byteorder="big")))
            payload = bytearray()
            for i, value in enumerate(data[offset:offset+size]):
                payload += value.to_bytes(4, byteorder="big")
                if self.debug:
                    debug_addr = addr + 4*(offset + i) if incr else addr
                    print("write 0x{:08x} @ 0x{:08x}".format(value, debug_addr))
            self._write(payload)
            offset += size
            length -= size
