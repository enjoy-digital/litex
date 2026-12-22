#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import os
import tempfile
import unittest

from litex.tools.remote.csr_builder import CSRBuilder

# Memory Comm --------------------------------------------------------------------------------------

class MemoryComm(CSRBuilder):
    """Comm stand-in, backed by a dict of 32-bit words."""
    def __init__(self, csr_csv):
        self.words = {}
        CSRBuilder.__init__(self, comm=self, csr_csv=csr_csv)

    def read(self, addr, length=None, burst="incr"):
        datas = [self.words.get(addr + 4*i, 0) for i in range(1 if length is None else length)]
        return datas[0] if length is None else datas

    def write(self, addr, datas):
        for i, data in enumerate(datas):
            self.words[addr + 4*i] = data

# Test CSR Builder ---------------------------------------------------------------------------------

class TestCSRBuilder(unittest.TestCase):
    def get_comm(self, ordering):
        lines = [
            "csr_base,core,0xf0000000,,",
            "csr_register,core_wide,0xf0000000,2,rw",
            "csr_register,core_narrow,0xf0000008,1,rw",
            "constant,config_csr_data_width,32,,",
            "constant,config_bus_address_width,32,,",
        ]
        if ordering is not None:
            lines.append(f"constant,config_csr_ordering_{ordering},None,,")
        with tempfile.TemporaryDirectory() as tmp:
            csr_csv = os.path.join(tmp, "csr.csv")
            with open(csr_csv, "w") as f:
                f.write("\n".join(lines) + "\n")
            return MemoryComm(csr_csv)

    def test_csr_ordering(self):
        for ordering, words in [
            (None,     [0x00000011, 0x22334455]),
            ("big",    [0x00000011, 0x22334455]),
            ("little", [0x22334455, 0x00000011]),
        ]:
            with self.subTest(ordering=ordering):
                comm = self.get_comm(ordering)
                comm.regs.core_wide.write(0x1122334455)
                self.assertEqual([comm.words[0xf0000000], comm.words[0xf0000004]], words)
                self.assertEqual(comm.regs.core_wide.read(), 0x1122334455)
                comm.regs.core_narrow.write(0x5a)
                self.assertEqual(comm.regs.core_narrow.read(), 0x5a)


if __name__ == "__main__":
    unittest.main()
