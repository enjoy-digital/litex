#
# This file is part of LiteX.
#
# Copyright (c) 2026 Denis Bodor <lefinnois@lefinnois.net>
# SPDX-License-Identifier: BSD-2-Clause

# Altera's Reset Release IP (intel_user_rst_clkgate).
#
# Required by Altera on Agilex devices: the fabric can start running before the configuration is
# complete, the design has to be held in reset until "ninit_done" is low. Instantiating only the
# altera_agilex_config_reset_release_endpoint primitive is not enough: it is the receiving side and
# has no source without this IP (Quartus Critical Warning 20759).

from migen import *

from litex.gen import *

# Agilex Reset Release -----------------------------------------------------------------------------

class AgilexResetRelease(LiteXModule):
    """Instantiate the Reset Release IP through Platform Designer (Quartus Prime Pro only).

    ``ninit_done`` is high until the FPGA configuration is complete, typically used to hold the PLL
    in reset: ``self.comb += pll.reset.eq(self.reset_release.ninit_done | ...)``.

    Only one instance can be added to a design.
    """
    # Device part number prefixes.
    families = {
        "A3C" : "Agilex 3",
        "A5D" : "Agilex 5",
        "A5E" : "Agilex 5",
        "AGF" : "Agilex 7",
        "AGI" : "Agilex 7",
        "AGM" : "Agilex 7",
    }

    def __init__(self, platform):
        self.ninit_done = Signal()

        # # #

        family = self.families.get(platform.device[:3])
        if family is None:
            raise ValueError(f"Unsupported device for Agilex Reset Release: {platform.device}.")

        platform.toolchain.add_qsys_system("reset_release", [
            "package require -exact qsys 24.1",
            "create_system reset_release",
            f"set_project_property DEVICE_FAMILY {{{family}}}",
            f"set_project_property DEVICE {{{platform.device}}}",
            "add_instance user_rst_clkgate intel_user_rst_clkgate",
            "add_interface ninit_done reset source",
            "set_interface_property ninit_done EXPORT_OF user_rst_clkgate.ninit_done",
            "save_system reset_release.qsys",
        ])
        platform.ips.add("ip/reset_release/reset_release_user_rst_clkgate.ip")
        self.specials += Instance("reset_release", o_ninit_done_ninit_done=self.ninit_done)
