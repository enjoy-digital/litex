#
# This file is part of LiteX.
#
# This file is Copyright (c) 2014-2022 Florent Kermarrec <florent@enjoy-digital.fr>
# This file is Copyright (c) 2013-2014 Sebastien Bourdeauducq <sb@m-labs.hk>
# This file is Copyright (c) 2019 Gabriel L. Somlo <somlo@cmu.edu>
# SPDX-License-Identifier: BSD-2-Clause

import os
import sys
import math
import time
import logging
import argparse
import inspect
import datetime

from migen import *

from litex.gen                import colorer
from litex.gen                import LiteXModule, LiteXContext
from litex.build.log         import buffer_build_log, start_pending_build_log
from litex.gen.genlib.misc    import WaitTimer
from litex.gen.fhdl.hierarchy import LiteXHierarchyExplorer

from litex.soc.interconnect.csr              import *
from litex.soc.interconnect.csr_eventmanager import *
from litex.soc.interconnect                  import csr_bus
from litex.soc.interconnect                  import stream
from litex.soc.interconnect                  import wishbone
from litex.soc.interconnect                  import axi
from litex.soc.interconnect                  import ahb

from litex.soc.integration.common import get_mem_data

# Helpers ------------------------------------------------------------------------------------------

def auto_int(x):
    return int(x, 0)

def build_time(with_time=True, utc=False):
    fmt = "%Y-%m-%d %H:%M:%S" if with_time else "%Y-%m-%d"
    timestamp = int(os.environ.get("SOURCE_DATE_EPOCH", time.time()))
    if utc or "SOURCE_DATE_EPOCH" in os.environ:
        return datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).strftime(fmt)
    return datetime.datetime.fromtimestamp(timestamp).strftime(fmt)

def parse_video_timing_resolution(timings):
    try:
        timing = timings if isinstance(timings, str) else timings[0]
        resolution = timing.split("@", 1)[0]
        hres, vres = resolution.split("x", 1)
        return timing, int(hres), int(vres)
    except (AttributeError, IndexError, ValueError) as e:
        raise ValueError("Video timings must use '<hres>x<vres>@...' format.") from e

def add_ip_address_constants(soc, name, ip_address, check_duplicate=True):
    _ip_address = ip_address.split(".")
    if len(_ip_address) != 4:
        raise ValueError("IP address must contain four octets.")
    for n in range(4):
        try:
            octet = int(_ip_address[n])
        except ValueError as e:
            raise ValueError("IP address octets must be decimal integers.") from e
        if not 0 <= octet < 256:
            raise ValueError("IP address octets must be between 0 and 255.")
        soc.add_constant(f"{name}{n+1}", octet, check_duplicate=check_duplicate)

def add_mac_address_constants(soc, name, mac_address, check_duplicate=True):
    if isinstance(mac_address, str):
        _mac_address = mac_address.split(":")
        if len(_mac_address) != 6:
            raise ValueError("MAC address must contain six octets.")
        for n in range(6):
            try:
                octet = int(_mac_address[n], 16)
            except ValueError as e:
                raise ValueError("MAC address octets must be hexadecimal integers.") from e
            if not 0 <= octet < 256:
                raise ValueError("MAC address octets must be between 0 and 255.")
            soc.add_constant(f"{name}{n+1}", octet, check_duplicate=check_duplicate)
    else:
        if not 0 <= mac_address < 2**48:
            raise ValueError("MAC address must fit in 48 bits.")
        for n in range(6):
            soc.add_constant(f"{name}{n+1}", (mac_address >> ((5 - n) * 8)) & 0xff, check_duplicate=check_duplicate)

def mem_decoder(address, size=0x10000000):
    size = 2**log2_int(size, False)
    if (address & (size - 1)) != 0:
        raise ValueError("address must be aligned on size.")
    address >>= 2 # bytes to words aligned
    size    >>= 2 # bytes to words aligned
    return lambda a: (a[log2_int(size):] == (address >> log2_int(size)))

# SoCError -----------------------------------------------------------------------------------------

class SoCError(Exception):
    pass

# SoCConstant --------------------------------------------------------------------------------------

def SoCConstant(value):
    return value

# SoCRegion ----------------------------------------------------------------------------------------

class SoCRegion:
    def __init__(self, origin=None, size=None, mode="rw", cached=True, linker=False, decode=True):
        self.logger    = logging.getLogger("SoCRegion")
        self.origin    = origin
        self.decode    = decode
        if (not isinstance(size, int)) or isinstance(size, bool):
            self.logger.error("Region size must be an {} (got {}).".format(
                colorer("integer"), colorer(repr(size), color="red")))
            raise SoCError()
        if size <= 0:
            self.logger.error("Region size must be {} (got {}).".format(
                colorer("positive"), colorer(size, color="red")))
            raise SoCError()
        self.size      = size
        if size != 2**log2_int(size, False):
            self.logger.info("Region size {} internally from {} to {}.".format(
                colorer("rounded", color="cyan"),
                colorer("0x{:08x}".format(size)),
                colorer("0x{:08x}".format(2**log2_int(size, False)))))
        self.size_pow2 = 2**log2_int(size, False)
        self.mode      = mode
        self.cached    = cached
        self.linker    = linker
        self.type      = ""

    @property
    def is_rom(self):
        return "w" not in self.mode

    def decoder(self, bus):
        origin = self.origin
        size   = self.size_pow2
        if (origin & (size - 1)) != 0:
            self.logger.error("Origin needs to be aligned on size:")
            self.logger.error(self)
            raise SoCError()
        if (not self.decode) or ((origin == 0) and (size == 2**bus.address_width)):
            return lambda a: True
        # Convert Origin/Size from bytes to words when the decoded address is word-aligned: AXI/AXI-
        # Lite interconnects pre-shift addresses to words before calling the decoder and Wishbone
        # buses carry word addresses natively with addressing="word". With addressing="byte", the
        # Wishbone Decoder sees raw byte addresses, so no conversion must be done.
        if not ((bus.standard == "wishbone") and (bus.addressing == "byte")):
            origin >>= int(math.log2(bus.data_width//8)) # bytes to words aligned.
            size   >>= int(math.log2(bus.data_width//8)) # bytes to words aligned.
        return lambda a: (a[log2_int(size):] == (origin >> log2_int(size)))

    def __str__(self):
        r = ""
        if self.origin is not None:
            r += "Origin: {:>16}, ".format(colorer("0x{:08x}".format(self.origin)))
        if self.size is not None:
            r += "Size: {:>16}, ".format(colorer("0x{:08x}".format(self.size)))
        r += "Mode: {:>11}, ".format(colorer(self.mode.upper()))
        r += "Cached: {:>13}, ".format(colorer(self.cached))
        r += "Linker: {:>13}".format(colorer(self.linker))
        return r

class SoCIORegion(SoCRegion):
    def __init__(self, origin=None, size=None, mode="rw", cached=False, linker=False, decode=True):
        SoCRegion.__init__(self, origin=origin, size=size, mode=mode, cached=cached, linker=linker, decode=decode)

# SoCCSRRegion -------------------------------------------------------------------------------------

class SoCCSRRegion:
    def __init__(self, origin, busword, obj, aliases=None):
        self.origin  = origin
        self.busword = busword
        self.obj     = obj
        self.aliases = [] if aliases is None else list(aliases)

# SoCBusHandler ------------------------------------------------------------------------------------

class SoCBusHandler(LiteXModule):
    supported_standard      = ["wishbone", "axi-lite", "axi"]
    supported_data_width    = [32, 64, 128, 256, 512]
    supported_address_width = [32, 64]
    supported_addressing    = ["word", "byte"]
    supported_interconnect  = ["shared", "crossbar"]
    supported_arbiter       = ["default", "transaction"]

    # Creation -------------------------------------------------------------------------------------
    def __init__(self, name="SoCBusHandler",
        standard         = "wishbone",
        data_width       = 32,
        address_width    = 32,
        addressing       = None,
        timeout          = int(1e6),
        bursting         = False,
        interconnect     = "shared", interconnect_register=True,
        arbiter          = "default",
        low_latency      = False,
        reserved_regions = None,
    ):
        self.logger = logging.getLogger(name)
        self.logger.info("Creating Bus Handler...")
        if reserved_regions is None:
            reserved_regions = {}

        # Check Bus Standard.
        if standard not in self.supported_standard:
            self.logger.error("Unsupported {} {}, supported are: {:s}".format(
                colorer("Bus standard", color="red"),
                colorer(standard),
                colorer(", ".join(self.supported_standard))))
            raise SoCError()

        # Check Bus Data Width.
        if data_width not in self.supported_data_width:
            self.logger.error("Unsupported {} {}, supported are: {:s}".format(
                colorer("Data Width", color="red"),
                colorer(data_width),
                colorer(", ".join(str(x) for x in self.supported_data_width))))
            raise SoCError()

        # Check Bus Address Width.
        if address_width not in self.supported_address_width:
            self.logger.error("Unsupported {} {}, supported are: {:s}".format(
                colorer("Address Width", color="red"),
                colorer(address_width),
                colorer(", ".join(str(x) for x in self.supported_address_width))))
            raise SoCError()

        # Resolve Addressing.
        # AXI / AXI-Lite are byte-addressed by spec — selecting "word" makes no sense there.
        # Wishbone defaults to "word" (the historical LiteX default) but "byte" is allowed for
        # designs that prefer byte-addressed peripherals. The bus handler's adapter logic already
        # crosses word/byte boundaries when masters and slaves disagree, so mixing is supported.
        default_addressing = {"wishbone": "word", "axi-lite": "byte", "axi": "byte"}[standard]
        if addressing is None:
            addressing = default_addressing
        if addressing not in self.supported_addressing:
            self.logger.error("Unsupported {} {}, supported are: {:s}".format(
                colorer("Addressing", color="red"),
                colorer(addressing),
                colorer(", ".join(self.supported_addressing))))
            raise SoCError()
        if standard in ["axi-lite", "axi"] and addressing != "byte":
            self.logger.error("{} addressing must be {} (got {}).".format(
                colorer(standard), colorer("byte"), colorer(addressing, color="red")))
            raise SoCError()

        # Check Bus Interconnect.
        if interconnect not in self.supported_interconnect:
            self.logger.error("Unsupported {} {}, supported are: {:s}".format(
                colorer("Interconnect", color="red"),
                colorer(interconnect),
                colorer(", ".join(self.supported_interconnect))))
            raise SoCError()
        if timeout is not None:
            timeout = int(timeout)
        if arbiter not in self.supported_arbiter:
            self.logger.error("Unsupported {} {}, supported are: {:s}".format(
                colorer("Bus Arbiter", color="red"),
                colorer(arbiter),
                colorer(", ".join(self.supported_arbiter))))
            raise SoCError()
        if standard != "wishbone" and arbiter != "default":
            self.logger.error("{} can only be used with {} Bus.".format(
                colorer("Bus Arbiter", color="red"),
                colorer("Wishbone")))
            raise SoCError()

        # Create Bus
        self.standard              = standard
        self.data_width            = data_width
        self.address_width         = address_width
        self.addressing            = addressing
        self.bursting              = bursting
        self.interconnect          = interconnect
        self.interconnect_register = interconnect_register
        self.arbiter               = arbiter
        self.low_latency           = low_latency
        self.masters               = {}
        self.slaves                = {}
        self.regions               = {}
        self.io_regions            = {}
        self.io_regions_check      = True
        self.timeout               = timeout
        self.logger.info("{}-bit {} Bus, {}GiB Address Space.".format(
            colorer(data_width), colorer(standard), colorer(2**address_width/2**30)))

        # Add reserved regions.
        self.logger.info("Adding {} Bus Regions...".format(colorer("reserved", color="cyan")))
        for name, region in reserved_regions.items():
            if isinstance(region, int):
                region = SoCRegion(origin=region, size=0x1000000)
            self.add_region(name, region)

        self.logger.info("Bus Handler {}.".format(colorer("created", color="green")))

    # Add/Alloc/Check Regions ----------------------------------------------------------------------
    def add_region(self, name, region):
        allocated = False
        if name in self.regions.keys() or name in self.io_regions.keys():
            self.logger.error("{} already declared as Region:".format(colorer(name, color="red")))
            self.logger.error(self)
            raise SoCError()
        # Check decoded Bus Regions fit in the Bus Address Space. SoCIORegions describe CPU-side
        # IO/cacheability windows and can be wider than the LiteX bus address width.
        if (isinstance(region, SoCRegion) and not isinstance(region, SoCIORegion) and
            (region.origin is not None)):
            if (region.origin < 0) or (self._region_overlap_end(region) > 2**self.address_width):
                self.logger.error("{} Region {} {}-bit Bus Address Space:".format(
                    colorer(name, color="red"),
                    colorer("does not fit in", color="red"),
                    colorer(self.address_width)))
                self.logger.error(str(region))
                raise SoCError()
        # Check if is SoCIORegion.
        if isinstance(region, SoCIORegion):
            io_regions = dict(self.io_regions)
            io_regions[name] = region
            # Check for overlap with others IO regions.
            overlap = self.check_regions_overlap(io_regions)
            if overlap is not None:
                self.logger.error("IO Region {} between {} and {}:".format(
                    colorer("overlap", color="red"),
                    colorer(overlap[0]),
                    colorer(overlap[1])))
                self.logger.error(str(io_regions[overlap[0]]))
                self.logger.error(str(io_regions[overlap[1]]))
                raise SoCError()
            # Re-check existing Bus Regions against the new IO Region: they were only validated
            # against the IO Regions present when they were added (e.g. Regions reserved/allocated
            # before the CPU adds its IO Regions). A cached Region must not lie in an IO Region and
            # an overlapping Region must be fully contained.
            if self.io_regions_check:
                for r_name, r in self.regions.items():
                    if self.check_regions_overlap({name: region, r_name: r}, check_linker=True) is None:
                        continue
                    if r.cached or (not self.check_region_is_in(r, region)):
                        self.logger.error("{} Region overlaps new IO Region {}{}:".format(
                            colorer(r_name, color="red"),
                            colorer(name),
                            " and is cached" if r.cached else " without being fully contained"))
                        self.logger.error(str(r))
                        self.logger.error(str(region))
                        raise SoCError()
            self.io_regions[name] = region
            self.logger.info("{} Region {} at {}.".format(
                colorer(name,    color="underline"),
                colorer("added", color="green"),
                str(region)))
        # Check if is SoCRegion
        elif isinstance(region, SoCRegion):
            # If no Origin specified, allocate Region.
            if region.origin is None:
                allocated = True
                region    = self.alloc_region(name, region.size, region.cached,
                    linker=region.linker, mode=region.mode, decode=region.decode)
                self.regions[name] = region
            # Else add Region.
            else:
                if self.io_regions_check:
                    io_region_name = self.check_region_overlap(
                        region, self.io_regions, check_linker=True)
                    if io_region_name is not None:
                        io_region = self.io_regions[io_region_name]
                        if not self.check_region_is_in(region, io_region):
                            self.logger.error("{} {}".format(
                                colorer(name + " Region overlaps IO region:", color="red"),
                                str(region)))
                            self.logger.error(str(io_region))
                            self.logger.error(self)
                            raise SoCError()
                        # If Region is an IO Region it is not cached.
                        if region.cached:
                            self.logger.error("{} {}".format(
                                colorer(name + " Region in IO region, it can't be cached:", color="red"),
                                str(region)))
                            self.logger.error(self)
                            raise SoCError()
                    else:
                        # If Region is not an IO Region it is cached.
                        if not region.cached:
                            self.logger.error("{} {}".format(
                                colorer(name + " Region not in IO region, it must be cached:", color="red"),
                                str(region)))
                            self.logger.error(self)
                            raise SoCError()
                regions = dict(self.regions)
                regions[name] = region
                # Check for overlap with others IO regions.
                overlap = self.check_regions_overlap(regions)
                if overlap is not None:
                    self.logger.error("Region {} between {} and {}:".format(
                        colorer("overlap", color="red"),
                        colorer(overlap[0]),
                        colorer(overlap[1])))
                    self.logger.error(str(regions[overlap[0]]))
                    self.logger.error(str(regions[overlap[1]]))
                    raise SoCError()
                self.regions[name] = region
            self.logger.info("{} Region {} at {}.".format(
                colorer(name, color="underline"),
                colorer("allocated" if allocated else "added", color="cyan" if allocated else "green"),
                str(region)))
        else:
            self.logger.error("{} is not a supported Region (got {}, expected SoCRegion/SoCIORegion).".format(
                colorer(name, color="red"),
                colorer(type(region).__name__, color="red")))
            raise SoCError()

    def alloc_region(self, name, size, cached=True, linker=False, mode="rw", decode=True):
        self.logger.info("Allocating {} Region of size {}...".format(
            colorer("Cached" if cached else "IO"),
            colorer("0x{:08x}".format(size))))

        # Limit Search Regions.
        if cached == False:
            search_regions = self.io_regions
        else:
            search_regions = {"main": SoCRegion(origin=0x00000000, size=2**self.address_width)}

        # Iterate on Search_Regions to find a Candidate.
        size_pow2 = 2**log2_int(size, False)
        for _, search_region in search_regions.items():
            # CPU IO windows can extend beyond the bus, but decoded slaves cannot.
            origin       = max(0, search_region.origin)
            search_limit = min(2**self.address_width, search_region.origin + search_region.size)
            while (origin + size_pow2) <= search_limit:
                # Align Origin on Size.
                if (origin%size_pow2):
                    origin += (size_pow2 - origin%size_pow2)
                    continue
                # Create a Candidate.
                candidate = SoCRegion(origin=origin, size=size, mode=mode,
                    cached=cached, linker=linker, decode=decode)
                overlap   = False
                if cached and self.io_regions_check and self.check_region_overlap(
                    candidate, self.io_regions, check_linker=True):
                    origin += size
                    continue
                # Check Candidate does not overlap with allocated existing regions.
                for _, allocated in self.regions.items():
                    if self.check_regions_overlap({"0": allocated, "1": candidate}, check_linker=True) is not None:
                        origin += size
                        overlap = True
                        break
                if not overlap:
                    # If no overlap, the Candidate is selected.
                    return candidate

        self.logger.error("Not enough Address Space to allocate Region.")
        raise SoCError()

    def check_regions_overlap(self, regions, check_linker=False):
        i = 0
        while i < len(regions):
            n0 =  list(regions.keys())[i]
            r0 = regions[n0]
            for n1 in list(regions.keys())[i+1:]:
                r1 = regions[n1]
                if r0.linker or r1.linker:
                    if not check_linker:
                        continue
                if r0.origin >= self._region_overlap_end(r1):
                    continue
                if r1.origin >= self._region_overlap_end(r0):
                    continue
                return (n0, n1)
            i += 1
        return None

    def _region_overlap_end(self, region):
        size = region.size if isinstance(region, SoCIORegion) else region.size_pow2
        return region.origin + size

    def check_region_overlap(self, region, regions, check_linker=False):
        for name, _region in regions.items():
            if self.check_regions_overlap(
                {"region": region, name: _region}, check_linker=check_linker) is not None:
                return name
        return None

    def check_region_is_in(self, region, container):
        is_in = True
        if not (region.origin >= container.origin):
            is_in = False
        if not (self._region_overlap_end(region) <= (container.origin + container.size)):
            is_in = False
        return is_in

    def check_region_is_io(self, region):
        is_io = False
        for _, io_region in self.io_regions.items():
            if self.check_region_is_in(region, io_region):
                is_io = True
        return is_io

    # Interface Helpers ---------------------------------------------------------------------------
    def _get_axi_id_width(self):
        id_widths = [
            interface.id_width for interface in list(self.masters.values()) + list(self.slaves.values())
            if isinstance(interface, axi.AXIInterface)
        ]
        return max(id_widths, default=1)

    def get_axi_id_width(self):
        """Return the AXI ID width required by already registered AXI interfaces."""
        return self._get_axi_id_width()

    def get_bus_standard_kwargs(self, with_axi_id_width=False):
        """Return constructor kwargs for cores that can expose the SoC bus standard natively."""
        kwargs = {
            "bus_standard": self.standard,
        }
        if with_axi_id_width and self.standard == "axi":
            kwargs["axi_id_width"] = self.get_axi_id_width()
        return kwargs

    def _get_interface_args(self, interface, data_width=None, address_width=None, addressing=None, clock_domain=None):
        args = {
            "data_width"    : interface.data_width if data_width    is None else data_width,
            "address_width" : interface.address_width if address_width is None else address_width,
            "addressing"    : interface.addressing if addressing    is None else addressing,
            "bursting"      : getattr(interface, "bursting", False),
            "mode"          : interface.mode,
        }
        if hasattr(interface, "clock_domain"):
            args["clock_domain"] = interface.clock_domain if clock_domain is None else clock_domain
        if isinstance(interface, axi.AXIInterface):
            args.update({
                "version"       : interface.version,
                "id_width"      : interface.id_width,
                "aw_user_width" : interface.aw.user_width,
                "w_user_width"  : interface.w.user_width,
                "b_user_width"  : interface.b.user_width,
                "ar_user_width" : interface.ar.user_width,
                "r_user_width"  : interface.r.user_width,
            })
        return args

    def _check_axi_id_widths(self):
        if self.standard != "axi":
            return
        id_width = self.get_axi_id_width()
        for name, slave in self.slaves.items():
            if isinstance(slave, axi.AXIInterface) and slave.id_width < id_width:
                self.logger.error("{} AXI Slave ID width ({}) smaller than Bus ID width ({}).".format(
                    colorer(name, color="red"),
                    colorer(slave.id_width),
                    colorer(id_width)))
                raise SoCError()

    # Add Master/Slave -----------------------------------------------------------------------------
    def add_adapter(self, name, interface, direction="m2s"):
        if direction not in ["m2s", "s2m"]:
            raise ValueError("direction must be m2s or s2m.")

        # Bus-Data-Width conversion helper.
        def bus_data_width_convert(interface, direction):
            # Same Data-Width, return un-modified interface.
            if interface.data_width == self.data_width:
                return interface
            # Different Data-Width: Return adapted interface.
            else:
                interface_cls = type(interface)
                converter_cls = {
                    wishbone.Interface   : wishbone.Converter,
                    axi.AXILiteInterface : axi.AXILiteConverter,
                    axi.AXIInterface     : axi.AXIConverter,
                }.get(interface_cls)
                if converter_cls is None:
                    self.logger.error("{} {} Data-Width conversion from {}-bit to {}-bit.".format(
                        colorer(name, color="red"),
                        colorer("no supported", color="red"),
                        colorer(interface.data_width),
                        colorer(self.data_width)))
                    raise SoCError()
                adapted_interface = interface_cls(**self._get_interface_args(interface, data_width=self.data_width))

                if direction == "m2s":
                    master, slave = interface, adapted_interface
                elif direction == "s2m":
                    master, slave = adapted_interface, interface
                converter = converter_cls(master=master, slave=slave)
                self.submodules += converter
                return adapted_interface

        # Bus-Addressing conversion helper.
        def bus_addressing_convert(interface, direction):
            # Same Addressing, return un-modified interface.
            if interface.addressing == self.addressing:
                return interface
            # AXI/AXI-Lite/AHB interface, Bus-Addressing conversion already handled in Bus-Standard conversion.
            elif isinstance(interface, (axi.AXIInterface, axi.AXILiteInterface, ahb.AHBInterface)):
                return interface
            # Different Addressing: Return adapted interface.
            else:
                interface_cls = type(interface)
                adapted_interface = interface_cls(**self._get_interface_args(interface,
                    data_width    = self.data_width,
                    address_width = self.address_width,
                    addressing    = self.addressing))
                address_shift = log2_int(interface.data_width//8)
                if direction == "m2s":
                    self.comb += interface.connect(adapted_interface, omit={"adr"})
                    if (interface.addressing == "word") and (self.addressing == "byte"):
                        self.comb += adapted_interface.adr[address_shift:].eq(interface.adr)
                    if (interface.addressing == "byte") and (self.addressing == "word"):
                        self.comb += adapted_interface.adr.eq(interface.adr[address_shift:])
                if direction == "s2m":
                    self.comb += adapted_interface.connect(interface, omit={"adr"})
                    if (interface.addressing == "word") and (self.addressing == "byte"):
                        self.comb += interface.adr.eq(adapted_interface.adr[address_shift:])
                    if (interface.addressing == "byte") and (self.addressing == "word"):
                        self.comb += interface.adr[address_shift:].eq(adapted_interface.adr)
                return adapted_interface

        # Bus-Standard conversion helper.
        def bus_standard_convert(interface, direction):
            main_bus_cls = {
                "wishbone": wishbone.Interface,
                "axi-lite": axi.AXILiteInterface,
                "axi"     : axi.AXIInterface,
            }[self.standard]
            # Same Bus-Standard: Return un-modified interface.
            if isinstance(interface, main_bus_cls):
                return interface
            # Different Bus-Standard: Return adapted interface.
            else:
                args = self._get_interface_args(interface,
                    data_width    = self.data_width,
                    address_width = self.address_width,
                    addressing    = self.addressing)
                if main_bus_cls is axi.AXIInterface:
                    args["id_width"] = self.get_axi_id_width()
                else:
                    for arg in [
                        "version",
                        "id_width",
                        "aw_user_width",
                        "w_user_width",
                        "b_user_width",
                        "ar_user_width",
                        "r_user_width",
                    ]:
                        args.pop(arg, None)
                adapted_interface = main_bus_cls(**args)
                if direction == "m2s":
                    master, slave = interface, adapted_interface
                elif direction == "s2m":
                    master, slave = adapted_interface, interface
                bridge_cls = {
                    # Bus from           , Bus to               , Bridge
                    (wishbone.Interface  , axi.AXILiteInterface): axi.Wishbone2AXILite,
                    (axi.AXILiteInterface, wishbone.Interface)  : axi.AXILite2Wishbone,
                    (wishbone.Interface  , axi.AXIInterface)    : axi.Wishbone2AXI,
                    (axi.AXILiteInterface, axi.AXIInterface)    : axi.AXILite2AXI,
                    (axi.AXIInterface,     axi.AXILiteInterface): axi.AXI2AXILite,
                    (axi.AXIInterface,     wishbone.Interface)  : axi.AXI2Wishbone,
                    (ahb.AHBInterface,     wishbone.Interface)  : ahb.AHB2Wishbone,
                }.get((type(master), type(slave)))
                if bridge_cls is None:
                    self.logger.error("{} {} Bus-Standard conversion from {} to {}.".format(
                        colorer(name, color="red"),
                        colorer("no supported", color="red"),
                        colorer(type(master).__name__),
                        colorer(type(slave).__name__)))
                    raise SoCError()
                bridge_kwargs = {}
                if getattr(bridge_cls, "supports_low_latency", False):
                    bridge_kwargs["low_latency"] = self.low_latency
                bridge = bridge_cls(master, slave, **bridge_kwargs)
                self.submodules += bridge
                return adapted_interface

        # Interface conversion.
        adapted_interface = interface
        adapted_interface = bus_data_width_convert(adapted_interface, direction)
        adapted_interface = bus_addressing_convert(adapted_interface, direction)
        adapted_interface =   bus_standard_convert(adapted_interface, direction)

        if type(interface) != type(adapted_interface) or interface.data_width != adapted_interface.data_width:
            fmt = "{name} Bus {adapted} from {from_bus} {from_bits}-bit to {to_bus} {to_bits}-bit."
            bus_names = {
                wishbone.Interface:   "Wishbone",
                axi.AXILiteInterface: "AXI-Lite",
                axi.AXIInterface:     "AXI",
                ahb.AHBInterface:     "AHB",
            }
            self.logger.info(fmt.format(
                name      = colorer(name),
                adapted   = colorer("adapted", color="cyan"),
                from_bus  = colorer(bus_names[type(interface)]),
                from_bits = colorer(interface.data_width),
                to_bus    = colorer(bus_names[type(adapted_interface)]),
                to_bits   = colorer(adapted_interface.data_width)))

        return adapted_interface

    # Add Remapper ---------------------------------------------------------------------------------
    def add_remapper(self, name, interface, origin, size, src_regions=None, dst_regions=None):
        interface_cls = type(interface)
        remapper_cls  = {
            wishbone.Interface   : wishbone.Remapper,
            axi.AXILiteInterface : axi.AXILiteRemapper,
            axi.AXIInterface     : axi.AXIRemapper,
        }[interface_cls]

        adapted_interface = interface_cls(**self._get_interface_args(interface))

        self.submodules += remapper_cls(interface, adapted_interface,
            origin      = origin,
            size        = size,
            src_regions = src_regions,
            dst_regions = dst_regions,
        )

        fmt = "{name} Bus {remapped} to {origin} (Size: {size})."
        self.logger.info(fmt.format(
            name     = colorer(name),
            remapped = colorer("remapped", color="cyan"),
            origin   = colorer(f"0x{origin:08x}"),
            size     = colorer(f"0x{size:08x}"),
        ))

        return adapted_interface

    # Add Slave Remapper ---------------------------------------------------------------------------
    def add_slave_remapper(self, name, interface, region, dst_region):
        interface_cls = type(interface)
        remapper_cls  = {
            wishbone.Interface   : wishbone.Remapper,
            axi.AXILiteInterface : axi.AXILiteRemapper,
            axi.AXIInterface     : axi.AXIRemapper,
        }[interface_cls]

        adapted_interface = interface_cls(**self._get_interface_args(interface,
            address_width = self.address_width))

        self.submodules += remapper_cls(adapted_interface, interface,
            src_regions = [region],
            dst_regions = [dst_region],
        )

        fmt = "{name} Bus {remapped} from {origin} to {dst_origin} (Size: {size})."
        self.logger.info(fmt.format(
            name       = colorer(name),
            remapped   = colorer("remapped", color="cyan"),
            origin     = colorer(f"0x{region.origin:08x}"),
            dst_origin = colorer(f"0x{dst_region.origin:08x}"),
            size       = colorer(f"0x{region.size:08x}"),
        ))

        return adapted_interface
    
    # Add Offset ---------------------------------------------------------------------------------
    def add_offset(self, name, interface, offset):
        interface_cls = type(interface)
        offset_cls  = {
            wishbone.Interface   : wishbone.Offset,
            axi.AXILiteInterface : axi.AXILiteOffset,
            axi.AXIInterface     : axi.AXIOffset,
        }[interface_cls]

        adapted_interface = interface_cls(**self._get_interface_args(interface,
            address_width = self.address_width))

        self.submodules += offset_cls(adapted_interface, interface, offset)

        fmt = "{name} Bus {action} by {offset}."
        self.logger.info(fmt.format(
            name   = colorer(name),
            action = colorer("offset", color="cyan"),
            offset = colorer(f"0x{offset:08x}"),
        ))

        return adapted_interface

    # Add Clock Domain Crossing -------------------------------------------------------------------
    def add_clock_domain_crossing(self, name, interface, clock_domain):
        if clock_domain in [None, "sys"]:
            return interface

        interface_cls = type(interface)
        cdc_cls = {
            wishbone.Interface   : wishbone.ClockDomainCrossing,
            axi.AXILiteInterface : axi.AXILiteClockDomainCrossing,
            axi.AXIInterface     : axi.AXIClockDomainCrossing,
        }.get(interface_cls)
        if cdc_cls is None:
            self.logger.error("{} {} Clock Domain Crossing for {}.".format(
                colorer(name, color="red"),
                colorer("unsupported", color="red"),
                colorer(interface_cls.__name__)))
            raise SoCError()

        sys_interface = interface_cls(**self._get_interface_args(interface, clock_domain="sys"))
        self.submodules += cdc_cls(sys_interface, interface, cd_from="sys", cd_to=clock_domain)

        self.logger.info("{} Bus {} from {} to {}.".format(
            colorer(name),
            colorer("clock-domain-crossed", color="cyan"),
            colorer("sys"),
            colorer(clock_domain)))

        return sys_interface

    def _check_name_available(self, collection, role, name):
        if name in collection:
            self.logger.error("{} {} as {}:".format(
                colorer(name),
                colorer("already declared", color="red"),
                role))
            self.logger.error(self)
            raise SoCError()

    def add_master(self, name=None, master=None, region=None):
        if name is None:
            name = "master{:d}".format(len(self.masters))
        self._check_name_available(self.masters, "Bus Master", name)
        if region:
            master = self.add_remapper(name, master, region.origin, region.size)
        if isinstance(master, wishbone.Interface) and master.addressing == "byte" and self.addressing == "word":
            self.logger.warning("{} byte-addressed Bus Master added to word-addressed main Bus; "
                "addresses driven by this master must be full byte addresses in the SoC memory map. "
                "For CSR accesses, use SoC.get_csr_address() rather than csr.address_map(..., origin=True).".format(
                    colorer(name, color="underline")))
        master = self.add_adapter(name, master, "m2s")
        self.masters[name] = master
        try:
            self._check_axi_id_widths()
        except Exception:
            del self.masters[name]
            raise
        self.logger.info("{} {} as Bus Master.".format(
            colorer(name,    color="underline"),
            colorer("added", color="green")))

    def add_controller(self, name=None, controller=None):
        self.add_master(name=name, master=controller)

    def add_slave(self, name=None, slave=None, region=None, strip_origin=False, clock_domain=None, dst_region=None):
        no_name   = name   is None
        no_region = region is None
        region_added = False
        if no_name and no_region:
            self.logger.error("Please {} {} and/or {} of Bus Slave.".format(
                colorer("specify", color="red"),
                colorer("name"),
                colorer("region")))
            raise SoCError()
        if no_name:
            name = "slave{:d}".format(len(self.slaves))
        self._check_name_available(self.slaves, "Bus Slave", name)
        if no_region:
            region = self.regions.get(name, None)
            if region is None:
                self.logger.error("{} Region {}.".format(
                    colorer(name),
                    colorer("not found", color="red")))
                raise SoCError()
        else:
            # SoCIORegions describe IO decode windows, not Slave mappings: accepting one here would
            # only register it in io_regions and crash with a KeyError at finalize.
            if isinstance(region, SoCIORegion):
                self.logger.error("{} Bus Slave Region must be a {} (use SoCRegion(cached=False) for a Slave in an IO Region).".format(
                    colorer(name, color="red"),
                    colorer("SoCRegion")))
                raise SoCError()
            self.add_region(name, region)
            region = self.regions[name]
            region_added = True
        # Check decoded Region origin alignment early, with the Slave's name (the decoder would
        # only raise at finalize, without naming the offending Region).
        if (region.origin is not None) and (region.origin & (region.size_pow2 - 1)):
            self.logger.error("{} Region origin must be aligned on size:".format(
                colorer(name, color="red")))
            self.logger.error(str(region))
            if region_added:
                self.regions.pop(name, None)
            raise SoCError()
        if dst_region is not None:
            if strip_origin:
                self.logger.error("{} Bus Slave cannot use both {} and {}.".format(
                    colorer(name, color="red"),
                    colorer("strip_origin"),
                    colorer("dst_region")))
                if region_added:
                    self.regions.pop(name, None)
                raise SoCError()
            if not isinstance(dst_region, SoCRegion) or isinstance(dst_region, SoCIORegion):
                self.logger.error("{} Bus Slave Destination Region must be a {}.".format(
                    colorer(name, color="red"),
                    colorer("SoCRegion")))
                if region_added:
                    self.regions.pop(name, None)
                raise SoCError()
            if dst_region.origin is None:
                self.logger.error("{} Bus Slave Destination Region origin must be specified:".format(
                    colorer(name, color="red")))
                self.logger.error(str(dst_region))
                if region_added:
                    self.regions.pop(name, None)
                raise SoCError()
            if dst_region.size < region.size:
                self.logger.error("{} Bus Slave Destination Region is smaller than source Region:".format(
                    colorer(name, color="red")))
                self.logger.error("Source:      " + str(region))
                self.logger.error("Destination: " + str(dst_region))
                if region_added:
                    self.regions.pop(name, None)
                raise SoCError()
        slave_regions = {slave_name: self.regions[slave_name] for slave_name in self.slaves}
        overlap_name = self.check_region_overlap(region, slave_regions, check_linker=True)
        if overlap_name is not None:
            self.logger.error("{} Bus Slave Region overlaps decoded Slave {}:".format(
                colorer(name, color="red"),
                colorer(overlap_name)))
            self.logger.error(str(region))
            self.logger.error(str(slave_regions[overlap_name]))
            if region_added:
                self.regions.pop(name, None)
            raise SoCError()
        try:
            if strip_origin:
                slave = self.add_offset(name, slave, self.regions[name].origin)
            if dst_region is not None:
                slave = self.add_slave_remapper(name, slave, region, dst_region)
            slave = self.add_clock_domain_crossing(name, slave, clock_domain)
            slave = self.add_adapter(name, slave, "s2m")
            self.slaves[name] = slave
            self._check_axi_id_widths()
        except Exception:
            self.slaves.pop(name, None)
            if region_added:
                self.regions.pop(name, None)
                self.io_regions.pop(name, None)
            raise
        self.logger.info("{} {} as Bus Slave.".format(
            colorer(name, color="underline"),
            colorer("added", color="green")))

    def add_peripheral(self, name=None, peripheral=None, region=None):
        self.add_slave(name=name, slave=peripheral, region=region)

    def get_address_width(self, standard, addressing=None):
        """Return address-signal bits for an interface spanning this bus's byte address space.

        Use the result as Wishbone ``adr_width`` for word addressing, or as AXI/AXI-Lite
        ``address_width``. The handler's own ``address_width`` is always measured in bytes.
        """
        if addressing is None:
            addressing = "word" if standard == "wishbone" else "byte"

        address_shift = log2_int(self.data_width//8)
        target_shift = address_shift if (
            (standard == "wishbone") and (addressing == "word")) else 0
        return self.address_width - target_shift

    def do_finalize(self):
        interconnect_p2p_cls = {
            "wishbone": wishbone.InterconnectPointToPoint,
            "axi-lite": axi.AXILiteInterconnectPointToPoint,
            "axi"     : axi.AXIInterconnectPointToPoint,
        }[self.standard]
        interconnect_shared_cls = {
            "wishbone": wishbone.InterconnectShared,
            "axi-lite": axi.AXILiteInterconnectShared,
            "axi"     : axi.AXIInterconnectShared,
        }[self.standard]
        interconnect_crossbar_cls = {
            "wishbone": wishbone.Crossbar,
            "axi-lite": axi.AXILiteCrossbar,
            "axi"     : axi.AXICrossbar,
        }[self.standard]

        self._interconnect = None
        if len(self.masters) and len(self.slaves):
            slave_name = next(iter(self.slaves))
            slave_region = self.regions[slave_name]
            unconditional_region = (
                not slave_region.decode or
                ((slave_region.origin == 0) and (slave_region.size_pow2 == 2**self.address_width))
            )
            # Point-to-point has no decoder or timeout, so only use it when neither is required.
            if ((len(self.masters) == 1)  and
                (len(self.slaves)  == 1)  and
                unconditional_region      and
                (self.timeout is None)):
                self._interconnect = interconnect_p2p_cls(
                    master = next(iter(self.masters.values())),
                    slave  = next(iter(self.slaves.values())))
            # Otherwise, use InterconnectShared/Crossbar.
            else:
                # Check Region decoder use.
                if len(self.regions) > 1:
                    for region in self.regions.values():
                        if region.decode == False:
                            self.logger.error("Only {} Region can be used when {} Decoder.".format(
                                colorer("one",       color="red"),
                                colorer("disabling", color="red"),
                            ))
                            self.logger.error(self)
                            raise SoCError()
                # Interconnect Logic.
                interconnect_cls = {
                    "shared"  : interconnect_shared_cls,
                    "crossbar": interconnect_crossbar_cls,
                }[self.interconnect]
                interconnect_kwargs = dict(
                    masters        = list(self.masters.values()),
                    slaves         = [(self.regions[n].decoder(self), s) for n, s in self.slaves.items()],
                    register       = self.interconnect_register,
                    timeout_cycles = self.timeout,
                )
                if self.standard == "wishbone":
                    interconnect_kwargs["arbiter"] = {
                        "default"     : "cycle",
                        "transaction" : "transaction",
                    }[self.arbiter]
                self._interconnect = interconnect_cls(**interconnect_kwargs)
            self.logger.info("Interconnect: {} ({} <-> {}).".format(
                colorer(self._interconnect.__class__.__name__),
                colorer(len(self.masters)),
                colorer(len(self.slaves))))

    # Str ------------------------------------------------------------------------------------------
    def __str__(self):
        r = "{}-bit {} Bus, {}GiB Address Space.\n".format(
            colorer(self.data_width), colorer(self.standard), colorer(2**self.address_width/2**30))
        r += "IO Regions: ({})\n".format(len(self.io_regions.keys())) if len(self.io_regions.keys()) else ""
        io_regions = {k: v for k, v in sorted(self.io_regions.items(), key=lambda item: item[1].origin)}
        for name, region in io_regions.items():
           r += colorer(name, color="underline") + " "*(20-len(name)) + ": " + str(region) + "\n"
        r += "Bus Regions: ({})\n".format(len(self.regions.keys())) if len(self.regions.keys()) else ""
        regions = {k: v for k, v in sorted(self.regions.items(), key=lambda item: item[1].origin)}
        for name, region in regions.items():
           r += colorer(name, color="underline") + " "*(20-len(name)) + ": " + str(region) + "\n"
        r += "Bus Masters: ({})\n".format(len(self.masters.keys())) if len(self.masters.keys()) else ""
        for name, m in self.masters.items():
           r += "- {} : {}\n".format(colorer(name, color="underline").ljust(25), colorer(m.mode))
        r += "Bus Slaves: ({})\n".format(len(self.slaves.keys())) if len(self.slaves.keys()) else ""
        for name, s in self.slaves.items():
           r += "- {} : {}\n".format(colorer(name, color="underline").ljust(25), colorer(s.mode))
        r = r[:-1]
        return r

# SoCLocHandler ------------------------------------------------------------------------------------

class SoCLocHandler(LiteXModule):
    # Creation -------------------------------------------------------------------------------------
    def __init__(self, name, n_locs):
        self.name   = name
        self.locs   = {}
        self.n_locs = n_locs

    # Add ------------------------------------------------------------------------------------------
    def add(self, name, n=None, use_loc_if_exists=False):
        allocated = False
        if not (use_loc_if_exists and name in self.locs.keys()):
            if name in self.locs.keys():
                self.logger.error("{} {} name {}.".format(
                    colorer(name), self.name, colorer("already used", color="red")))
                self.logger.error(self)
                raise SoCError()
            if n in self.locs.values():
                self.logger.error("{} {} Location {}.".format(
                    colorer(n), self.name, colorer("already used", color="red")))
                self.logger.error(self)
                raise SoCError()
            if n is None:
                allocated = True
                n = self.alloc(name)
            else:
                if n < 0:
                    self.logger.error("{} {} Location should be {}.".format(
                        colorer(n),
                        self.name,
                        colorer("positive", color="red")))
                    raise SoCError()
                if n >= self.n_locs:
                    self.logger.error("{} {} Location {} than maximum: {}.".format(
                        colorer(n),
                        self.name,
                        colorer("higher", color="red"),
                        colorer(self.n_locs)))
                    raise SoCError()
            self.locs[name] = n
        else:
            n = self.locs[name]
        self.logger.info("{} {} {} at Location {}.".format(
            colorer(name, color="underline"),
            self.name,
            colorer("allocated" if allocated else "added", color="cyan" if allocated else "green"),
            colorer(n)))

    # Alloc ----------------------------------------------------------------------------------------
    def alloc(self, name):
        for n in range(self.n_locs):
            if n not in self.locs.values():
                return n
        self.logger.error("Not enough Locations.")
        self.logger.error(self)
        raise SoCError()

    # Str ------------------------------------------------------------------------------------------
    def __str__(self):
        r = "{} Locations: ({})\n".format(self.name, len(self.locs.keys())) if len(self.locs.keys()) else ""
        locs = {k: v for k, v in sorted(self.locs.items(), key=lambda item: item[1])}
        length = 0
        for name in locs.keys():
            if len(name) > length: length = len(name)
        for name in locs.keys():
           r += "- {}{}: {}\n".format(colorer(name, color="underline"), " "*(length + 1 - len(name)), colorer(self.locs[name]))
        return r

# SoCCSRHandler ------------------------------------------------------------------------------------

class SoCCSRHandler(SoCLocHandler):
    supported_data_width    = [8, 32]
    supported_address_width = [14, 15, 16, 17, 18]
    supported_alignment     = [32]
    supported_paging        = [0x400, 0x800, 0x1000, 0x2000, 0x4000]
    supported_ordering      = ["big", "little"]

    # Creation -------------------------------------------------------------------------------------
    def __init__(self, data_width=32, address_width=14, alignment=32, paging=0x800, ordering="big", reserved_csrs=None):
        SoCLocHandler.__init__(self, "CSR", n_locs=alignment//8*(2**address_width)//paging)
        self.logger = logging.getLogger("SoCCSRHandler")
        self.logger.info("Creating CSR Handler...")
        if reserved_csrs is None:
            reserved_csrs = {}

        # Check CSR Data Width.
        if data_width not in self.supported_data_width:
            self.logger.error("Unsupported {} {}, supported are: {:s}".format(
                colorer("Data Width", color="red"),
                colorer(data_width),
                colorer(", ".join(str(x) for x in self.supported_data_width))))
            raise SoCError()

        # Check CSR Address Width.
        if address_width not in self.supported_address_width:
            self.logger.error("Unsupported {} {} supported are: {:s}".format(
                colorer("Address Width", color="red"),
                colorer(address_width),
                colorer(", ".join(str(x) for x in self.supported_address_width))))
            raise SoCError()

        # Check CSR Alignment.
        if alignment not in self.supported_alignment:
            self.logger.error("Unsupported {}: {} supported are: {:s}".format(
                colorer("Alignment", color="red"),
                colorer(alignment),
                colorer(", ".join(str(x) for x in self.supported_alignment))))
            raise SoCError()
        if data_width > alignment:
            self.logger.error("Alignment ({}) {} Data Width ({})".format(
                colorer(alignment),
                colorer("should be >=", color="red"),
                colorer(data_width)))
            raise SoCError()

        # Check CSR Paging.
        if paging not in self.supported_paging:
            self.logger.error("Unsupported {} 0x{}, supported are: {:s}".format(
                colorer("Paging", color="red"),
                colorer("{:x}".format(paging)),
                colorer(", ".join("0x{:x}".format(x) for x in self.supported_paging))))
            raise SoCError()

        # Check CSR Ordering.
        if ordering not in self.supported_ordering:
            self.logger.error("Unsupported {} {}, supported are: {:s}".format(
                colorer("Ordering", color="red"),
                colorer("{}".format(ordering)),
                colorer(", ".join("{}".format(x) for x in self.supported_ordering))))
            raise SoCError()

        # Create CSR Handler.
        self.data_width    = data_width
        self.address_width = address_width
        self.alignment     = alignment
        self.paging        = paging
        self.ordering      = ordering
        self.masters       = {}
        self.regions       = {}
        self.aliases       = {}
        self.logger.info("{}-bit CSR Bus, {}-bit Aligned, {}KiB Address Space, {}B Paging, {} Ordering (Up to {} Locations).".format(
            colorer(self.data_width),
            colorer(self.alignment),
            colorer(2**self.address_width/2**10),
            colorer(self.paging),
            colorer(self.ordering),
            colorer(self.n_locs)))

        # Add reserved CSRs.
        self.logger.info("Adding {} CSRs...".format(colorer("reserved", color="cyan")))
        for name, n in reserved_csrs.items():
            self.add(name, n)

        self.logger.info("CSR Handler {}.".format(colorer("created", color="green")))

    # Add Master -----------------------------------------------------------------------------------
    def add_master(self, name=None, master=None):
        if name is None:
            name = "master{:d}".format(len(self.masters))
        if name in self.masters.keys():
            self.logger.error("{} {} as CSR Master:".format(
                colorer(name),
                colorer("already declared", color="red")))
            self.logger.error(self)
            raise SoCError()
        if master.data_width != self.data_width:
            self.logger.error("{} Master/Handler Data Width {} ({} vs {}).".format(
                colorer(name),
                colorer("mismatch", color="red"),
                colorer(master.data_width),
                colorer(self.data_width)))
            raise SoCError()
        self.masters[name] = master
        self.logger.info("{} {} as CSR Master.".format(
            colorer(name,    color="underline"),
            colorer("added", color="green")))

    # Add Region -----------------------------------------------------------------------------------
    def add_region(self, name, region):
        # Type check.
        if not isinstance(region, SoCCSRRegion):
            self.logger.error("{} is not a {}.".format(
                colorer(name, color="red"),
                colorer("SoCCSRRegion")))
            raise SoCError()
        # Duplicate-name check.
        if name in self.regions:
            self.logger.error("CSR Region {} {}.".format(
                colorer(name, color="red"),
                colorer("already declared")))
            raise SoCError()
        region_aliases = []
        for alias in region.aliases + self.aliases.get(name, []):
            if alias not in region_aliases:
                region_aliases.append(alias)
        for region_name, aliases in self.aliases.items():
            if name in aliases:
                self.logger.error("CSR Region {} conflicts with alias of {}.".format(
                    colorer(name, color="red"),
                    colorer(region_name)))
                raise SoCError()
        for alias in region_aliases:
            if alias in self.regions:
                self.logger.error("CSR Alias {} conflicts with an existing CSR Region.".format(
                    colorer(alias, color="red")))
                raise SoCError()
            for region_name, aliases in self.aliases.items():
                if (region_name != name) and (alias in aliases):
                    self.logger.error("CSR Alias {} already targets {}.".format(
                        colorer(alias, color="red"),
                        colorer(region_name)))
                    raise SoCError()
        region.aliases = region_aliases
        if region_aliases:
            self.aliases[name] = region_aliases
        # Origin alignment check (origin must land on a paging boundary).
        if (region.origin % self.paging) != 0:
            self.logger.error("CSR Region {} origin 0x{:08x} {} CSR paging 0x{:x}.".format(
                colorer(name, color="red"),
                region.origin,
                colorer("not aligned on", color="red"),
                self.paging))
            raise SoCError()
        self.regions[name] = region

    # Add Alias ------------------------------------------------------------------------------------
    def add_alias(self, name, alias):
        if name == alias:
            self.logger.error("CSR Alias {} cannot target itself.".format(colorer(name, color="red")))
            raise SoCError()
        if alias in self.regions:
            self.logger.error("CSR Alias {} conflicts with an existing CSR Region.".format(
                colorer(alias, color="red")))
            raise SoCError()
        for region_name, aliases in self.aliases.items():
            if alias in aliases:
                self.logger.error("CSR Alias {} already targets {}.".format(
                    colorer(alias, color="red"),
                    colorer(region_name)))
                raise SoCError()

        aliases = self.aliases.setdefault(name, [])
        aliases.append(alias)
        if name in self.regions:
            self.regions[name].aliases.append(alias)

    # Address map ----------------------------------------------------------------------------------
    def address_map(self, name, memory=None, origin=False):
        # Append memory name_override to base name if provided.
        if memory is not None:
            name = name + "_" + memory.name_override

        # Add name if not already in self.locs; reuse existing if possible.
        if self.locs.get(name, None) is None:
            self.add(name, use_loc_if_exists=True)

        # If origin=True, return origin address (location * paging).
        if origin:
            return self.locs[name] * self.paging
        # Else, return location.
        else:
            return self.locs[name]

    # Str ------------------------------------------------------------------------------------------
    def __str__(self):
        r = "{}-bit CSR Bus, {}-bit Aligned, {}KiB Address Space, {}B Paging, {} Ordering (Up to {} Locations).\n".format(
            colorer(self.data_width),
            colorer(self.alignment),
            colorer(2**self.address_width/2**10),
            colorer(self.paging),
            colorer(self.ordering),
            colorer(self.n_locs))
        r += SoCLocHandler.__str__(self)
        r = r[:-1]
        return r

# SoCIRQHandler ------------------------------------------------------------------------------------

class SoCIRQHandler(SoCLocHandler):
    # Creation -------------------------------------------------------------------------------------
    def __init__(self, n_irqs=32, reserved_irqs=None):
        SoCLocHandler.__init__(self, "IRQ", n_locs=n_irqs)
        self.logger = logging.getLogger("SoCIRQHandler")
        self.logger.info("Creating IRQ Handler...")
        if reserved_irqs is None:
            reserved_irqs = {}
        self.enabled = False

        # Check IRQ Number.
        if ((not isinstance(n_irqs, int)) or isinstance(n_irqs, bool) or
            not (0 <= n_irqs <= 32)):
            self.logger.error("Unsupported IRQs number: {} supported are: {:s}".format(
                colorer(n_irqs, color="red"), colorer("Integer from 0 to 32", color="green")))
            raise SoCError()

        # Create IRQ Handler.
        self.logger.info("IRQ Handler (up to {} Locations).".format(colorer(n_irqs)))

        # Adding reserved IRQs.
        self.logger.info("Adding {} IRQs...".format(colorer("reserved", color="cyan")))
        for name, n in reserved_irqs.items():
            SoCLocHandler.add(self, name, n)

        self.logger.info("IRQ Handler {}.".format(colorer("created", color="green")))

    # Enable ---------------------------------------------------------------------------------------
    def enable(self):
        self.enabled = True

    # Add ------------------------------------------------------------------------------------------
    def add(self, name, *args, **kwargs):
        if self.enabled:
            SoCLocHandler.add(self, name, *args, **kwargs)
        else:
            self.logger.error("Attempted to add {} IRQ but SoC does {}.".format(
                colorer(name), colorer("not support IRQs", color="red")))
            raise SoCError()

    # Str ------------------------------------------------------------------------------------------
    def __str__(self):
        r ="IRQ Handler (up to {} Locations).\n".format(colorer(self.n_locs))
        r += SoCLocHandler.__str__(self)
        r = r[:-1]
        return r

# SoCController ------------------------------------------------------------------------------------

class SoCController(LiteXModule):
    def __init__(self, with_reset=True, with_scratch=True, with_errors=True):
        if with_reset:
            self._reset = CSRStorage(fields=[
                CSRField("soc_rst", size=1, pulse=True, description="Write ``1`` to reset the full SoC (pulse reset)."),
                CSRField("cpu_rst", size=1,             description="Write ``1`` to reset the CPU(s) of the SoC (hold reset)."),
            ])
        if with_scratch:
            self._scratch = CSRStorage(32, reset=0x12345678, description="""
                Use this register as a scratch space to verify that software read/write accesses
                to the Wishbone/CSR bus are working correctly. The initial reset value of 0x12345678
                can be used to verify endianness.""")
        if with_errors:
            self._bus_errors = CSRStatus(32, description="Total number of Wishbone bus errors (timeouts) since start.")

        # # #

        # Reset
        if with_reset:
            self.soc_rst = self._reset.fields.soc_rst
            self.cpu_rst = self._reset.fields.cpu_rst

        # Errors
        if with_errors:
            self.bus_error = Signal()
            bus_errors     = Signal(32)
            self.sync += [
                If(bus_errors != (2**len(bus_errors)-1),
                    If(self.bus_error, bus_errors.eq(bus_errors + 1))
                )
            ]
            self.comb += self._bus_errors.status.eq(bus_errors)

# SoC ----------------------------------------------------------------------------------------------

class SoC(LiteXModule):
    mem_map = {}
    def __init__(self, platform, sys_clk_freq,
        bus_standard         = "wishbone",
        bus_data_width       = 32,
        bus_address_width    = 32,
        bus_addressing       = None,
        bus_timeout          = int(1e6),
        bus_bursting         = False,
        bus_interconnect     = "shared",
        bus_arbiter          = "default",
        bus_low_latency      = False,
        bus_reserved_regions = None,

        csr_data_width       = 32,
        csr_address_width    = 14,
        csr_paging           = 0x800,
        csr_ordering         = "big",
        csr_reserved_csrs    = None,

        irq_n_irqs           = 32,
        irq_reserved_irqs    = None,
        ):
        # Create logging config only if not already configured.
        if not len(logging.root.handlers):
            logging.basicConfig(level=logging.INFO)
        start_pending_build_log(platform.name)
        buffer_build_log()
        self.logger = logging.getLogger("SoC")
        self.logger.info(colorer("        __   _ __      _  __  ", color="bright"))
        self.logger.info(colorer("       / /  (_) /____ | |/_/  ", color="bright"))
        self.logger.info(colorer("      / /__/ / __/ -_)>  <    ", color="bright"))
        self.logger.info(colorer("     /____/_/\\__/\\__/_/|_|  ", color="bright"))
        self.logger.info(colorer("  Build your hardware, easily!", color="bright"))

        self.logger.info(colorer("-"*80, color="bright"))
        self.logger.info(colorer("Creating SoC... ({})".format(build_time())))
        self.logger.info(colorer("-"*80, color="bright"))
        self.logger.info("FPGA device : {}.".format(platform.device))
        self.logger.info("System clock: {:3.3f}MHz.".format(sys_clk_freq/1e6))

        # SoC attributes ---------------------------------------------------------------------------
        self.platform     = platform
        self.sys_clk_freq = int(sys_clk_freq) # Do conversion to int here to allow passing float to SoC.
        self.constants    = {}
        self.config       = {}
        self.csr_regions  = {}
        self.soc_reset_requests = {}
        self.mem_map      = dict(self.mem_map)

        # Set Top-Level to LiteXContext.
        LiteXContext.top = self

        # SoC Bus Handler --------------------------------------------------------------------------
        self.bus = SoCBusHandler(
            standard         = bus_standard,
            data_width       = bus_data_width,
            address_width    = bus_address_width,
            addressing       = bus_addressing,
            timeout          = bus_timeout,
            bursting         = bus_bursting,
            interconnect     = bus_interconnect,
            arbiter          = bus_arbiter,
            low_latency      = bus_low_latency,
            reserved_regions = bus_reserved_regions,
           )

        # SoC CSR Handler --------------------------------------------------------------------------
        self.csr = SoCCSRHandler(
            data_width    = csr_data_width,
            address_width = csr_address_width,
            alignment     = 32,
            paging        = csr_paging,
            ordering      = csr_ordering,
            reserved_csrs = csr_reserved_csrs,
        )

        # SoC IRQ Handler --------------------------------------------------------------------------
        self.irq = SoCIRQHandler(
            n_irqs        = irq_n_irqs,
            reserved_irqs = irq_reserved_irqs
        )

        self.logger.info(colorer("-"*80, color="bright"))
        self.logger.info(colorer("Initial SoC:"))
        self.logger.info(colorer("-"*80, color="bright"))
        self.logger.info(self.bus)
        self.logger.info(self.csr)
        self.logger.info(self.irq)
        self.logger.info(colorer("-"*80, color="bright"))

        # SoC Configs ------------------------------------------------------------------------------
        self.add_config("PLATFORM_NAME", platform.name)
        self.add_config("CLOCK_FREQUENCY", int(sys_clk_freq))

    # SoC Helpers ----------------------------------------------------------------------------------
    def check_if_exists(self, name):
        if hasattr(self, name):
            self.logger.error("{} submodule already {}.".format(
                colorer(name),
                colorer("declared", color="red")))
            raise SoCError()

    def add_constant(self, name, value=None, check_duplicate=True):
        name = name.upper()
        if name in self.constants.keys():
            if check_duplicate:
                self.logger.error("{} Constant already {}.".format(
                    colorer(name),
                    colorer("declared", color="red")))
                raise SoCError()
        self.constants[name] = SoCConstant(value)

    def add_config(self, name, value=None, check_duplicate=True):
        name = "CONFIG_" + name
        self.add_constant(name, value, check_duplicate=check_duplicate)

    def add_csr_alias(self, name, alias):
        self.csr.add_alias(name, alias)

    def add_soc_reset_request(self, name, reset, hold_reset=None):
        if name in self.soc_reset_requests.keys():
            self.logger.error("{} SoC Reset Request already {}.".format(
                colorer(name),
                colorer("declared", color="red")))
            raise SoCError()
        self.soc_reset_requests[name] = (reset, hold_reset)

    def check_bios_requirements(self):
        # Check for required Peripherals.
        for periph in ["timer0"]:
            if periph not in self.csr.locs.keys():
                self.logger.error("BIOS needs {} peripheral to be {}.".format(
                    colorer(periph),
                    colorer("used", color="red")))
                self.logger.error(self.bus)
                raise SoCError()

        # Check for required Memory Regions.
        for mem in ["rom", "sram"]:
            if mem not in self.bus.regions.keys():
                self.logger.error("BIOS needs {} Region to be {} as Bus or Linker Region.".format(
                    colorer(mem),
                    colorer("defined", color="red")))
                self.logger.error(self.bus)
                raise SoCError()

    # SoC Main Components --------------------------------------------------------------------------

    # Add Controller -------------------------------------------------------------------------------
    def add_controller(self, name="ctrl", **kwargs):
        self.check_if_exists(name)
        self.logger.info("Controller {} {}.".format(
            colorer(name, color="underline"),
            colorer("added", color="green")))
        self.add_module(name=name, module=SoCController(**kwargs))

    # Add/Init RAM ---------------------------------------------------------------------------------
    def add_ram(self, name, origin, size, contents=None, mode="rwx"):
        if contents is None:
            contents = []
        ram_cls = {
            "wishbone": wishbone.SRAM,
            "axi-lite": axi.AXILiteSRAM,
            "axi"     : axi.AXISRAM,
        }[self.bus.standard]
        interface_cls = {
            "wishbone": wishbone.Interface,
            "axi-lite": axi.AXILiteInterface,
            "axi"     : axi.AXIInterface,
        }[self.bus.standard]
        interface_kwargs = {}
        if self.bus.standard == "axi":
            interface_kwargs["id_width"] = self.bus.get_axi_id_width()
        ram_bus = interface_cls(
            data_width    = self.bus.data_width,
            address_width = self.bus.address_width,
            bursting      = self.bus.bursting,
            **interface_kwargs,
        )
        self.check_if_exists(name)
        ram = ram_cls(size, bus=ram_bus, init=contents, read_only=("w" not in mode), name=name)
        self.bus.add_slave(name=name, slave=ram.bus, region=SoCRegion(origin=origin, size=size, mode=mode))
        self.logger.info("RAM {} {} {}.".format(
            colorer(name),
            colorer("added", color="green"),
            self.bus.regions[name]))
        self.add_module(name=name, module=ram)
        if contents:
            self.add_config(f"{name}_INIT", 1)

    def init_ram(self, name, contents=None, auto_size=False):
        if contents is None:
            contents = []
        # RAM Parameters.
        ram        = getattr(self, name, None)
        ram_region = self.bus.regions.get(name, None)
        if ram is None or ram_region is None:
            self.logger.error("RAM {} {}.".format(
                colorer(name, color="red"),
                colorer("not found", color="red")))
            raise SoCError()
        ram_type   = "ROM" if ram_region.is_rom else "RAM"
        contents_size = (self.bus.data_width // 8) * len(contents)

        # Size Check.
        if ram_region.size < contents_size:
            self.logger.error("Contents Size ({}) {} {} Size ({}).".format(
                colorer(f"0x{contents_size:x}"),
                colorer("exceeds", color="red"),
                ram_type,
                colorer(f"0x{ram_region.size:x}"),
            ))
            raise SoCError()

        # RAM Initialization.
        self.logger.info("Initializing {} {} with contents (Size: {}).".format(
            ram_type,
            colorer(name),
            colorer(f"0x{contents_size:x}")))
        ram.mem.init = contents

        # RAM Auto-Resize (Optional). Skip on empty contents: resizing would create a depth-0
        # Memory that only fails much later, at elaboration, with a cryptic error.
        if auto_size and contents and ram_region.is_rom:
            self.logger.info("Auto-Resizing {} {} from {} to {}.".format(
                ram_type,
                colorer(name),
                colorer(f"0x{ram_region.size:x}"),
                colorer(f"0x{contents_size:x}")))
            ram.mem.depth = len(contents)

    # Add/Init ROM ---------------------------------------------------------------------------------
    def add_rom(self, name, origin, size, contents=None, mode="rx"):
        self.add_ram(name, origin, size, contents, mode=mode)

    def init_rom(self, name, contents=None, auto_size=True):
        self.init_ram(name, contents, auto_size)

    # Add HyperRAM ---------------------------------------------------------------------------------
    def add_hyperram(self, name="hyperram", pads=None, origin=None, size=None, mode="rwx",
        region_name=None, number=None, cached=True, linker=False, module=None,
        l2_cache_size           = 0,
        l2_cache_reverse        = True,
        l2_cache_full_memory_we = True,
        **kwargs):
        if size is None:
            self.logger.error("HyperRAM requires {}.".format(colorer("size", color="red")))
            raise SoCError()
        l2_cache_size_valid = (
            isinstance(l2_cache_size, int) and l2_cache_size >= 0 and
            (l2_cache_size == 0 or (
                l2_cache_size >= 8 and not (l2_cache_size & (l2_cache_size - 1))))
        )
        if not l2_cache_size_valid:
            self.logger.error("HyperRAM L2 cache size must be zero or a power of two of at least 8 bytes.")
            raise SoCError()
        for arg in ["bus_standard", "axi_id_width", "sys_clk_freq"]:
            if arg in kwargs:
                self.logger.error("HyperRAM {} is derived from the SoC by add_hyperram().".format(
                    colorer(arg, color="red")))
                raise SoCError()

        # Imports.
        from litex.soc.cores.hyperbus import HyperRAM

        # Parameters.
        if region_name is None:
            region_name = name
        if origin is None:
            origin = self.mem_map.get(region_name, None)
        # Core.
        self.check_if_exists(name)
        if module is not None:
            # Pre-built HyperRAM controller (ex: litex.soc.cores.hyperram.HyperRAMController).
            hyperram = module
        else:
            if pads is None:
                pads = self.platform.request(name) if number is None else self.platform.request(name, number)
            bus_kwargs = (
                {"bus_standard": "wishbone"} if l2_cache_size else
                self.bus.get_bus_standard_kwargs(with_axi_id_width=True)
            )
            hyperram = HyperRAM(
                pads         = pads,
                sys_clk_freq = self.sys_clk_freq,
                **bus_kwargs,
                **kwargs,
            )

        # Optional L2 Cache.
        bus = hyperram.bus
        if l2_cache_size:
            bus      = wishbone.Interface(data_width=32, address_width=32, addressing="word")
            cache_wb = hyperram.bus
            if isinstance(hyperram.bus, axi.AXIInterface):
                cache_wb = wishbone.Interface(data_width=hyperram.bus.data_width, address_width=32, addressing="word")
                self.add_module(name=f"{name}_wb2axi", module=axi.Wishbone2AXI(cache_wb, hyperram.bus))
            cache = wishbone.Cache(
                cachesize = l2_cache_size//4,
                master    = bus,
                slave     = cache_wb,
                reverse   = l2_cache_reverse,
            )
            if l2_cache_full_memory_we:
                cache = FullMemoryWE()(cache)
            self.add_module(name="{}_cache".format(name), module=cache)

        self.bus.add_slave(name=region_name, slave=bus, region=SoCRegion(
            origin = origin,
            size   = size,
            mode   = mode,
            cached = cached,
            linker = linker))
        if l2_cache_size:
            self._declare_l2_cache(region_name, l2_cache_size)
        self.add_module(name=name, module=hyperram)
        self.logger.info("HyperRAM {} {} {}.".format(
            colorer(name),
            colorer("added", color="green"),
            self.bus.regions[region_name]))
        return hyperram

    # Declare L2 Cache -----------------------------------------------------------------------------
    def _declare_l2_cache(self, region_name, size):
        # Each region can have its own L2 Cache: the software flushes them from the regions.
        self.bus.regions[region_name].l2_size = size
        # CONFIG_L2_SIZE is the size of the largest one.
        self.add_config("L2_SIZE", max(size, self.constants.get("CONFIG_L2_SIZE", 0)), check_duplicate=False)

    # Add CSR Bridge -------------------------------------------------------------------------------
    def add_csr_bridge(self, name="csr", origin=None, with_register=False):
        csr_bridge_cls = {
            "wishbone": wishbone.Wishbone2CSR,
            "axi-lite": axi.AXILite2CSR,
            "axi"     : axi.AXILite2CSR, # Note: CSR is a slow bus so using AXI-Lite is fine.
        }[self.bus.standard]
        bus_bridge_cls = {
            "wishbone": wishbone.Interface,
            "axi-lite": axi.AXILiteInterface,
            "axi"     : axi.AXILiteInterface,
        }[self.bus.standard]
        csr_bridge_name = f"{name}_bridge"
        self.check_if_exists(csr_bridge_name)
        data_width     = self.csr.data_width
        # CSR data can be narrower than its address stride. Keep AXI transfers aligned to
        # that stride: a data-width converter to 8 bits would write four successive CSRs.
        bus_data_width = self.bus.data_width if self.bus.standard == "wishbone" else self.csr.alignment
        csr_bridge = csr_bridge_cls(
            bus_bridge_cls(
                address_width = self.bus.address_width,
                data_width    = bus_data_width),
            bus_csr = csr_bus.Interface(
                address_width = self.csr.address_width,
                data_width    = data_width,
                alignment     = self.csr.alignment),
            register = with_register)
        self.logger.info("CSR Bridge {} {}.".format(
            colorer(name, color="underline"),
            colorer("added", color="green")))
        self.add_module(name=csr_bridge_name, module=csr_bridge)
        csr_size   = 2**(self.csr.address_width + 2)
        csr_decode = getattr(getattr(self, "cpu", None), "csr_decode", True)
        csr_region = SoCRegion(origin=origin, size=csr_size, cached=False, decode=csr_decode)
        bus_standard = {
            "wishbone": "wishbone",
            "axi-lite": "axi-lite",
            "axi"     : "axi-lite",
        }[self.bus.standard]
        bus = getattr(csr_bridge, bus_standard.replace("-", "_"))
        self.bus.add_slave(name=name, slave=bus, region=csr_region)
        self.csr.add_master(name=name, master=csr_bridge.csr)
        self.add_config("CSR_DATA_WIDTH", self.csr.data_width)
        self.add_config("CSR_ALIGNMENT",  self.csr.alignment)
        self.add_config(f"CSR_ORDERING_{self.csr.ordering.upper()}")

    def get_csr_address(self, name, memory=None):
        """Return the main-bus byte address of a CSR bank or CSR memory.

        ``self.csr.address_map(..., origin=True)`` returns a CSR-local offset.
        This helper adds the SoC CSR bus origin and should be used by main-bus
        masters that access CSRs through the CSR bridge.
        """
        csr_origin = self.mem_map.get("csr", None)
        if csr_origin is None and "csr" in self.bus.regions:
            csr_origin = self.bus.regions["csr"].origin
        if csr_origin is None:
            self.logger.error("CSR main-bus origin is not defined.")
            raise SoCError()
        return csr_origin + self.csr.address_map(name, memory=memory, origin=True)

    # Add CPU --------------------------------------------------------------------------------------
    def add_cpu(self, name="vexriscv", variant="standard", reset_address=None, cfu=None):
        from litex.soc.cores import cpu

        # Check that CPU is supported.
        if name not in cpu.CPUS.keys():
            supported_cpus = []
            cpu_name_length = max([len(cpu_name) for cpu_name in map(str, cpu.CPUS.keys())])
            for cpu_name in sorted(map(str, cpu.CPUS.keys())):
                cpu_cls  = cpu.CPUS[cpu_name]
                cpu_desc = f"{cpu_cls.family}\t/ {cpu_cls.category}"
                supported_cpus += [f"- {cpu_name}{' '*(cpu_name_length - len(cpu_name))} ({cpu_desc})"]
            self.logger.error("{} CPU {}, supported are: \n{}".format(
                colorer(name),
                colorer("not supported", color="red"),
                colorer("\n".join(supported_cpus))))
            raise SoCError()

        # Add CPU.
        cpu_cls = cpu.CPUS[name]
        if (variant not in cpu_cls.variants) and (cpu_cls is not cpu.CPUNone):
            self.logger.error("{} CPU variant {}, supported are: \n - {}".format(
                colorer(variant),
                colorer("not supported", color="red"),
                colorer("\n - ".join(sorted(cpu_cls.variants)))))
            raise SoCError()
        self.check_if_exists("cpu")
        if cpu_cls is cpu.CPUNone:
            self.cpu = cpu_cls(self.bus.data_width, self.bus.address_width)
        else:
            self.cpu = cpu_cls(self.platform, variant)
        self.logger.info("CPU {} {}.".format(
            colorer(name, color="underline"),
            colorer("added", color="green")))

        # Validate the CPU integration contract used below.
        required_attrs = ["io_regions", "mem_map", "periph_buses", "memory_buses", "endianness"]
        if not isinstance(self.cpu, cpu.CPUNone):
            required_attrs += ["reset"]
        for attr in required_attrs:
            if not hasattr(self.cpu, attr):
                self.logger.error("CPU {} missing required attribute {}.".format(
                    colorer(name, color="underline"),
                    colorer(attr, color="red")))
                raise SoCError()

        # Add optional CFU plugin.
        if cfu is not None:
            if isinstance(self.cpu, cpu.CPUNone):
                self.logger.error("CPU CFU requires a CPU.")
                raise SoCError()
            if "cfu" not in variant or not hasattr(self.cpu, "add_cfu"):
                self.logger.error("CPU CFU requires a CFU-capable CPU variant.")
                raise SoCError()
            self.cpu.add_cfu(cfu_filename=cfu)
        elif "cfu" in variant and hasattr(self.cpu, "add_cfu"):
            self.logger.error("CPU CFU variant requires a CFU file/instance.")
            raise SoCError()

        # Update SoC with CPU constraints.
        # IO regions.
        for n, (origin, size) in enumerate(self.cpu.io_regions.items()):
            self.logger.info("CPU {} {} IO Region {} at {} (Size: {}).".format(
                colorer(name, color="underline"),
                colorer("adding", color="cyan"),
                colorer(n),
                colorer(f"0x{origin:08x}"),
                colorer(f"0x{size:08x}")))
            self.bus.add_region("io{}".format(n), SoCIORegion(origin=origin, size=size, cached=False))
        # Mapping.
        if isinstance(self.cpu, cpu.CPUNone):
            # With CPUNone, give priority to User's mapping.
            self.mem_map = {**self.cpu.mem_map, **self.mem_map}
            # With CPUNone, disable IO regions check.
            self.bus.io_regions_check = False
        else:
            # Override User's mapping with CPU constrainted mapping (and warn User).
            soc_core_mem_map = {
                "rom"      : 0x00000000,
                "sram"     : 0x01000000,
                "main_ram" : 0x40000000,
            }
            for n, origin in self.cpu.mem_map.items():
                if n in self.mem_map.keys() and self.mem_map[n] != self.cpu.mem_map[n]:
                    log = self.logger.info if self.mem_map[n] == soc_core_mem_map.get(n, None) else self.logger.warning
                    log("CPU {} {} {} mapping from {} to {}.".format(
                        colorer(name, color="underline"),
                        colorer("overriding", color="cyan"),
                        colorer(n),
                        colorer(f"0x{self.mem_map[n]:08x}"),
                        colorer(f"0x{self.cpu.mem_map[n]:08x}")))
            self.mem_map.update(self.cpu.mem_map)

        # Add Bus Masters/CSR/IRQs.
        if not isinstance(self.cpu, cpu.CPUNone):
            # Reset Address.
            if reset_address is None:
                reset_address = self.mem_map["rom"]
            self.logger.info("CPU {} {} reset address to {}.".format(
                colorer(name, color="underline"),
                colorer("setting", color="cyan"),
                colorer(f"0x{reset_address:08x}")))
            self.cpu.set_reset_address(reset_address)
            if not hasattr(self.cpu, "reset_address"):
                self.logger.error("CPU {} did not expose a reset_address after set_reset_address().".format(
                    colorer(name, color="underline")))
                raise SoCError()

            # Bus Masters.
            self.logger.info("CPU {} {} Bus Master(s).".format(
                colorer(name, color="underline"),
                colorer("adding", color="cyan")))
            for n, cpu_bus in enumerate(self.cpu.periph_buses):
                self.bus.add_master(name="cpu_bus{}".format(n), master=cpu_bus)

            # Interrupts.
            if hasattr(self.cpu, "interrupt"):
                self.logger.info("CPU {} {} Interrupt(s).".format(
                    colorer(name, color="underline"),
                    colorer("adding", color="cyan")))
                self.irq.enable()
                cpu_interrupts          = dict(self.cpu.interrupts)
                cpu_reserved_interrupts = dict(getattr(self.cpu, "reserved_interrupts", {}))
                duplicate_interrupts    = set(cpu_interrupts).intersection(cpu_reserved_interrupts)
                if duplicate_interrupts:
                    self.logger.error("CPU {} interrupt(s) also marked as reserved: {}.".format(
                        colorer(name, color="underline"),
                        colorer(", ".join(sorted(duplicate_interrupts)), color="red")))
                    raise SoCError()
                self.cpu.interrupts = {**cpu_interrupts, **cpu_reserved_interrupts}
                self.cpu._integrated_interrupts = cpu_interrupts
                self.cpu._reserved_interrupts   = cpu_reserved_interrupts
                for irq_name, loc in self.cpu.interrupts.items():
                    self.irq.add(irq_name, loc)
                self.add_config("CPU_HAS_INTERRUPT")

            # Create optional DMA Bus (for Cache Coherence).
            if hasattr(self.cpu, "dma_bus"):
                if isinstance(self.cpu.dma_bus, wishbone.Interface):
                    dma_bus_standard = "wishbone"
                elif isinstance(self.cpu.dma_bus, axi.AXILiteInterface):
                    dma_bus_standard = "axi-lite"
                elif isinstance(self.cpu.dma_bus, axi.AXIInterface):
                    dma_bus_standard = "axi"
                else:
                    self.logger.error("CPU {} DMA bus type {} is {}.".format(
                        colorer(name, color="underline"),
                        colorer(type(self.cpu.dma_bus).__name__),
                        colorer("not supported", color="red")))
                    raise SoCError()
                self.logger.info("CPU {} {} DMA Bus.".format(
                    colorer(name, color="underline"),
                    colorer("adding", color="cyan"))
                )
                self.dma_bus = SoCBusHandler(
                    name             = "SoCDMABusHandler",
                    standard         = dma_bus_standard,
                    data_width       = self.cpu.dma_bus.data_width,
                    address_width    = self.cpu.dma_bus.address_width,
                    bursting         = self.cpu.dma_bus.bursting
                )
                # The DMA bus has a single slave (the CPU's DMA port) covering the entire address
                # space — size the region to the bus's address_width so the decoder generates the
                # always-match lambda regardless of whether the CPU exposes a 32-bit or 64-bit
                # DMA bus.
                self.dma_bus.add_slave(name="dma", slave=self.cpu.dma_bus,
                    region=SoCRegion(origin=0x00000000, size=2**self.cpu.dma_bus.address_width))

            # Connect SoCController's reset to CPU reset.
            if hasattr(self, "ctrl"):
                self.comb += self.cpu.reset.eq(
                    # Reset the CPU on...
                    getattr(self.ctrl, "soc_rst", 0) | # Full SoC Reset command...
                    getattr(self.ctrl, "cpu_rst", 0)   # or on CPU Reset command.
                )
            self.add_config("CPU_RESET_ADDR", reset_address)

        # Add CPU's SoC components (if any).
        if hasattr(self.cpu, "add_soc_components"):
            self.logger.info("CPU {} {} SoC components.".format(
                colorer(name, color="underline"),
                colorer("adding", color="cyan")))
            self.cpu.add_soc_components(soc=self)

        # Add constants.
        self.add_config(f"CPU_TYPE_{name}")
        self.add_config(f"CPU_VARIANT_{str(variant.split('+')[0])}")
        self.add_config("CPU_FAMILY",     getattr(self.cpu, "family",     "Unknown"))
        self.add_config("CPU_NAME",       getattr(self.cpu, "name",       "Unknown"))
        self.add_config("CPU_HUMAN_NAME", getattr(self.cpu, "human_name", "Unknown"))
        if hasattr(self.cpu, "nop"):
            self.add_config("CPU_NOP", self.cpu.nop)

    # Add Timer ------------------------------------------------------------------------------------
    def add_timer(self, name="timer0"):
        from litex.soc.cores.timer import Timer
        self.check_if_exists(name)
        self.add_module(name=name, module=Timer())
        if self.irq.enabled:
            self.irq.add(name, use_loc_if_exists=True)

    # Add Watchdog ---------------------------------------------------------------------------------
    def add_watchdog(self, name="watchdog0", width=32, crg_rst=None, reset_delay=None, initial_cycles=0):
        from litex.soc.cores.watchdog import Watchdog

        # The target can create its CRG after SoCCore.__init__. Generate the watchdog's
        # reset request now and resolve its default destination during finalization.
        self.check_if_exists(name)
        if crg_rst is None:
            crg_rst = Signal(name=f"{name}_rst")
            self.add_soc_reset_request(name, crg_rst)
        if reset_delay is None:
            reset_delay = self.sys_clk_freq

        halted = getattr(self.cpu, "o_halted", None) if hasattr(self, "cpu") else None

        watchdog = Watchdog(width=width, crg_rst=crg_rst, reset_delay=int(reset_delay), halted=halted,
            initial_cycles=initial_cycles)
        self.add_module(name=name, module=watchdog)

        if self.irq.enabled:
            self.irq.add(name, use_loc_if_exists=True)

    # SoC finalization -----------------------------------------------------------------------------
    def _get_crg_reset_signal(self, with_sys_reset_fallback=True):
        crg_rst = getattr(self.crg, "rst", None)
        if isinstance(crg_rst, Signal):
            return crg_rst

        if not with_sys_reset_fallback:
            return None

        crg_cd_sys = getattr(self.crg, "cd_sys", None)
        cd_sys_rst = getattr(crg_cd_sys, "rst", None)
        if isinstance(cd_sys_rst, Signal):
            return cd_sys_rst

        return None

    def _get_crg_reset_hold_signal(self):
        # PLLs able to hold their Clock Domains in reset while running expose a hold signal.
        crg_pll  = getattr(self.crg, "pll", None)
        pll_hold = getattr(crg_pll, "hold", None)
        if isinstance(pll_hold, Signal):
            return pll_hold

        return None

    def _finalize_reset(self):
        if not hasattr(self, "crg"):
            return

        crg_rst = self._get_crg_reset_signal(
            with_sys_reset_fallback=bool(self.soc_reset_requests))
        crg_rst_hold = self._get_crg_reset_hold_signal()
        soc_rst      = getattr(getattr(self, "ctrl", None), "soc_rst", None)
        hold_rst     = None

        for reset, hold_reset in self.soc_reset_requests.values():
            if (crg_rst_hold is not None) and (hold_reset is not None):
                hold_rst = hold_reset if hold_rst is None else hold_rst | hold_reset
            else:
                soc_rst = reset if soc_rst is None else soc_rst | reset

        # Connect SoC Reset to CRG's rst when present. Some simple/sim CRGs don't expose a
        # separate rst signal, so fall back to the sys clock-domain reset in this case.
        if (crg_rst is not None) and (soc_rst is not None):
            self.comb += If(soc_rst, crg_rst.eq(1))

        # Efinity SoCs keep the PLL running and hold clock-domain resets through the hold signal
        # of the PLL (forces its lock signal low). This avoids reset/clock interlocks when the
        # request comes from debug logic clocked by sys_clk.
        if (crg_rst_hold is not None) and (hold_rst is not None):
            self.comb += If(hold_rst, crg_rst_hold.eq(1))

    def _finalize_bus(self):
        csr_origin = self.mem_map.get("csr", None)
        if csr_origin is None:
            self.logger.error("CSR main-bus origin is not defined.")
            raise SoCError()
        self.add_csr_bridge(
            name          = "csr",
            origin        = csr_origin,
            with_register = hasattr(self, "sdram"),
        )

        self.bus.finalize()
        if hasattr(self, "ctrl") and self.bus.timeout is not None:
            if hasattr(self.ctrl, "bus_error") and hasattr(self.bus._interconnect, "timeout"):
                self.comb += self.ctrl.bus_error.eq(self.bus._interconnect.timeout.error)
        self.add_config("BUS_STANDARD",      self.bus.standard)
        self.add_config("BUS_DATA_WIDTH",    self.bus.data_width)
        self.add_config("BUS_ADDRESS_WIDTH", self.bus.address_width)
        self.add_config("BUS_BURSTING",      int(self.bus.bursting))

    def _finalize_dma_bus(self):
        if hasattr(self, "dma_bus"):
            self.dma_bus.finalize()
            self.add_config("CPU_HAS_DMA_BUS")

    def _finalize_csr(self):
        # Collect CSRs created on the Main Module.
        main_csrs = dict()
        for name, obj in self.__dict__.items():
            if isinstance(obj, (CSR, CSRStorage, CSRStatus)):
                main_csrs[name] = obj

        # Add Main CSRs to a "main" Sub-Module and delete it from Main Module.
        if main_csrs:
            self.check_if_exists("main")
            self.main = LiteXModule()
            for name, csr in main_csrs.items():
                setattr(self.main, name, csr)
                delattr(self, name)

        # SoC CSR Interconnect ---------------------------------------------------------------------
        self.csr_bankarray = csr_bus.CSRBankArray(self,
            address_map        = self.csr.address_map,
            data_width         = self.csr.data_width,
            address_width      = self.csr.address_width,
            alignment          = self.csr.alignment,
            paging             = self.csr.paging,
            ordering           = self.csr.ordering)
        if len(self.csr.masters) and len(self.csr_bankarray.get_buses()):
            self.csr_interconnect = csr_bus.InterconnectShared(
                masters = list(self.csr.masters.values()),
                slaves  = self.csr_bankarray.get_buses())

        # Add CSRs regions.
        for name, csrs, mapaddr, rmap in self.csr_bankarray.banks:
            self.csr.add_region(name, SoCCSRRegion(
                origin   = (self.bus.regions["csr"].origin + self.csr.paging*mapaddr),
                busword  = self.csr.data_width,
                obj      = csrs))

        # Add Memory regions.
        for name, memory, mapaddr, mmap in self.csr_bankarray.srams:
            self.csr.add_region(name + "_" + memory.name_override, SoCCSRRegion(
                origin  = (self.bus.regions["csr"].origin + self.csr.paging*mapaddr),
                busword = self.csr.data_width,
                obj     = memory))

        # Sort CSR regions by origin.
        self.csr.regions = {k: v for k, v in sorted(self.csr.regions.items(), key=lambda item: item[1].origin)}

        # Add CSRs / Config items to constants.
        for name, constant in self.csr_bankarray.constants:
            self.add_constant(name + "_" + constant.name, constant.value.value)

    def _finalize_cpu_reset_address(self):
        # Check if CPU Reset Address is in a defined Region.
        if hasattr(self, "cpu") and hasattr(self.cpu, "reset_address"):
            cpu_reset_address_valid = False
            for name, container in self.bus.regions.items():
                if self.bus.check_region_is_in(
                    region    = SoCRegion(origin=self.cpu.reset_address, size=self.bus.data_width//8),
                    container = container):
                    cpu_reset_address_valid = True
                    # If we have a ROM, make the CPU use it.
                    if name == "rom":
                        self.cpu.use_rom = True

            # If CPU Reset Address Check is enabled and Reset Address is invalid, raise SoCError.
            if self.cpu.reset_address_check and (not cpu_reset_address_valid):
                self.logger.error("CPU needs {} to be in a {} Region.".format(
                    colorer("reset address 0x{:08x}".format(self.cpu.reset_address)),
                    colorer("defined", color="red")))
                self.logger.error(self.bus)
                raise SoCError()

    def _finalize_irq(self):
        if hasattr(self, "cpu") and hasattr(self.cpu, "interrupt"):
            self.add_config("CPU_INTERRUPTS", max(self.irq.locs.values(), default=-1) + 1)
            for name, loc in sorted(self.irq.locs.items()):
                if name in self.cpu.interrupts.keys():
                    continue
                if loc >= len(self.cpu.interrupt):
                    self.logger.error("{} IRQ Location {} exceeds CPU interrupt width {}.".format(
                        colorer(name, color="red"), colorer(loc), colorer(len(self.cpu.interrupt))))
                    raise SoCError()
                if hasattr(self, name):
                    module = getattr(self, name)
                    if hasattr(module, "ev"):
                        irq = module.ev.irq
                    elif isinstance(module, EventManager):
                        irq = module.irq
                    elif hasattr(module, "irq"):
                        irq = module.irq
                    else:
                        self.logger.error("IRQ/EventManager {} in {} submodule.".format(
                            colorer("not found", color="red"),
                            colorer(name)))
                        raise SoCError()
                    self.comb += self.cpu.interrupt[loc].eq(irq)
                else:
                    self.logger.warning("{} IRQ has no matching submodule/direct source and will be left {}.".format(
                        colorer(name),
                        colorer("unconnected", color="yellow")))
                self.add_constant(name + "_INTERRUPT", loc)
                for alias in self.csr.aliases.get(name, []):
                    self.add_constant(alias + "_INTERRUPT", loc)

    def _log_finalized(self):
        self.logger.info(colorer("-"*80, color="bright"))
        self.logger.info(colorer("Finalized SoC:"))
        self.logger.info(colorer("-"*80, color="bright"))
        self.logger.info(self.bus)
        if hasattr(self, "dma_bus"):
            self.logger.info(self.dma_bus)
        self.logger.info(self.csr)
        self.logger.info(self.irq)
        self.logger.info(colorer("-"*80, color="bright"))

    def _finalize_exports(self):
        for region in self.bus.regions.values():
            region.length = region.size
            region.type   = "cached" if region.cached else "io"
            if region.linker:
                region.type += "+linker"
        self.csr_regions = self.csr.regions
        for name, value in self.config.items():
            self.add_config(name, value)

    def _log_hierarchy(self):
        self.logger.info(colorer("-"*80, color="bright"))
        self.logger.info(colorer("SoC Hierarchy:"))
        self.logger.info(colorer("-"*80, color="bright"))
        self.logger.info(LiteXHierarchyExplorer(top=self, depth=None))
        self.logger.info(colorer("-"*80, color="bright"))

    def finalize(self):
        if self.finalized:
            return
        self._finalize_reset()
        self._finalize_bus()
        self._finalize_dma_bus()
        self._finalize_csr()
        self._finalize_cpu_reset_address()
        self._finalize_irq()
        self._log_finalized()

        # Finalize submodules ----------------------------------------------------------------------
        Module.finalize(self)

        self._finalize_exports()
        self._log_hierarchy()

    # SoC build ------------------------------------------------------------------------------------
    def get_build_name(self):
        return getattr(self, "build_name", self.platform.name)

    def build(self, *args, **kwargs):
        self.build_name = kwargs.pop("build_name", self.platform.name)
        if self.build_name and self.build_name[0].isdigit():
            self.build_name = f"_{self.build_name}"
        kwargs.update({"build_name": self.build_name})
        return self.platform.build(self, *args, **kwargs)

# LiteXSoC -----------------------------------------------------------------------------------------

class LiteXSoC(SoC):
    # Add Identifier -------------------------------------------------------------------------------
    def add_identifier(self, name="identifier", identifier="LiteX SoC", with_build_time=True):
        from litex.soc.cores.identifier import Identifier
        self.check_if_exists(name)
        if with_build_time:
            identifier += " " + build_time()
        else:
            self.add_config("BIOS_NO_BUILD_TIME")
        self.add_module(name=name, module=Identifier(identifier))
        self.add_config(name, identifier)

    # Add _phy -> .phy compatibility ---------------------------------------------------------------
    def __getattr__(self, name):
        if name.endswith("_phy"):
            try:
                return object.__getattribute__(self, name[:-4]).phy
            except AttributeError:
                pass
        return super().__getattr__(name)

    # Add UART -------------------------------------------------------------------------------------
    def add_uart(self, name="uart", uart_name="serial", uart_pads=None, baudrate=115200, fifo_depth=16, with_dynamic_baudrate=False, rx_fifo_rx_we=False, csr_aliases=None):
        # Imports.
        from litex.soc.cores import uart

        # Checks.
        if baudrate <= 0:
            self.logger.error("UART {} {}: must be positive.".format(
                colorer("baudrate"), colorer(baudrate, color="red")))
            raise SoCError()
        if fifo_depth <= 0:
            self.logger.error("UART {} {}: must be positive.".format(
                colorer("fifo_depth"), colorer(fifo_depth, color="red")))
            raise SoCError()

        # Core.
        self.check_if_exists(name)
        supported_uarts = uart.get_uart_supported_names()
        if uart_pads is None:
            uart_pads_name = "serial" if uart_name == "sim" else uart_name
            uart_pads      = self.platform.request(uart_pads_name, loose=True)
            if (uart_pads is None) and (uart_name == "usb_acm"):
                uart_pads = self.platform.request("usb")
        if (uart_pads is None) and (uart_name not in supported_uarts):
            self.logger.error("{} UART {}, supported are: \n{}.".format(
                colorer(uart_name),
                colorer("not supported/found on board", color="red"),
                colorer("- " + "\n- ".join(supported_uarts))))
            raise SoCError()

        # UARTBone.
        if uart_name in ["uartbone", "crossover+uartbone"]:
            self.add_uartbone(baudrate=baudrate, with_dynamic_baudrate=with_dynamic_baudrate)

        uart_core = uart.get_uart_core(
            uart_name              = uart_name,
            uart_pads              = uart_pads,
            platform               = self.platform,
            clk_freq               = self.sys_clk_freq,
            baudrate               = baudrate,
            fifo_depth             = fifo_depth,
            with_dynamic_baudrate  = with_dynamic_baudrate,
            rx_fifo_rx_we          = rx_fifo_rx_we,
        )

        # No UART Core (e.g. pure "uartbone"): don't allocate an IRQ/Configs for a UART that does
        # not exist.
        if uart_core is None:
            return

        # Add UART.
        self.add_module(name=name, module=uart_core)
        if csr_aliases is None:
            csr_aliases = ["uart"] if name == "uart0" else []
        for alias in csr_aliases:
            self.add_csr_alias(name, alias)

        if rx_fifo_rx_we:
            self.add_config(f"{name}_RX_FIFO_RX_WE", 1)
            for alias in csr_aliases:
                self.add_config(f"{alias}_RX_FIFO_RX_WE", 1)

        # IRQ.
        if self.irq.enabled:
            self.irq.add(name, use_loc_if_exists=True)
        else:
            self.add_constant("UART_POLLING", check_duplicate=False)

    # Add UARTBone ---------------------------------------------------------------------------------
    def add_uartbone(self, name="uartbone", uart_name="serial", clk_freq=None, baudrate=115200, cd="sys", with_dynamic_baudrate=False):
        if clk_freq is None:
            clk_freq = self.sys_clk_freq
        if clk_freq <= 0:
            self.logger.error("UARTBone {} {}: must be positive.".format(
                colorer("clk_freq"), colorer(clk_freq, color="red")))
            raise SoCError()
        if baudrate <= 0:
            self.logger.error("UARTBone {} {}: must be positive.".format(
                colorer("baudrate"), colorer(baudrate, color="red")))
            raise SoCError()

        # Imports.
        from litex.soc.cores import uart

        # Core.
        self.check_if_exists(name)
        uartbone_phy = uart.UARTPHY(self.platform.request(uart_name), clk_freq, baudrate, with_dynamic_baudrate=with_dynamic_baudrate)
        uartbone     = uart.UARTBone(
            phy           = uartbone_phy,
            clk_freq      = clk_freq,
            cd            = cd,
            address_width = self.bus.address_width)
        self.add_module(name=name,          module=uartbone)
        self.bus.add_master(name=name, master=uartbone.wishbone)

    # Add CPU JTAG Debug ---------------------------------------------------------------------------
    def add_cpu_jtag_debug(self, chain=4, clk_freq=10e6, clock_domain="sys", transport="user"):
        """Connect CPU debug through a Xilinx USER chain or a CSR-driven JTAG TAP.

        The CPU supplies its debug module and clock-domain crossing. ``clk_freq`` is the
        maximum USER-chain TCK frequency used for timing analysis, not a generated clock.
        """
        from litex.soc.cores.jtag import JTAGBitbang, XilinxJTAG

        self.check_if_exists("cpu_jtag_debug")
        if transport not in ["user", "csr"]:
            raise ValueError("CPU JTAG debug transport must be user or csr.")
        if transport == "csr":
            connect_jtag = getattr(getattr(self, "cpu", None), "connect_jtag", None)
            if not callable(connect_jtag):
                self.logger.error("CSR CPU JTAG debug requires a CPU with connect_jtag(pads).")
                raise SoCError()
            self.cpu_jtag_debug = jtag = JTAGBitbang()
            connect_jtag(jtag)
            return

        if not math.isfinite(clk_freq) or clk_freq <= 0:
            raise ValueError("CPU JTAG debug clock frequency must be finite and positive.")

        ports = ("clk", "tdi", "tdo", "enable", "capture", "shift", "update", "reset")
        cpu = getattr(self, "cpu", None)
        if not all(hasattr(cpu, f"jtag_{port}") for port in ports):
            self.logger.error("CPU JTAG debug requires a CPU with a JTAG instruction interface; "
                              "an external JTAG TAP cannot be connected to a USER chain.")
            raise SoCError()
        primitive = XilinxJTAG.get_primitive(self.platform.device)
        if not self.platform.jtag_support or primitive is None:
            self.logger.error(f"CPU JTAG debug is not supported on {self.platform.device}.")
            raise SoCError()
        if XilinxJTAG.get_tdi_delay(self.platform.device):
            self.logger.error("CPU JTAG debug does not yet support the delayed BSCAN TDI "
                              f"on {self.platform.device}.")
            raise SoCError()
        self.cpu_jtag_debug = jtag = XilinxJTAG(primitive, chain=chain, platform=self.platform)
        self.comb += [
            cpu.jtag_clk.eq(jtag.tck),
            cpu.jtag_tdi.eq(jtag.tdi),
            cpu.jtag_enable.eq(jtag.sel),
            cpu.jtag_capture.eq(jtag.capture),
            cpu.jtag_shift.eq(jtag.shift),
            cpu.jtag_update.eq(jtag.update),
            cpu.jtag_reset.eq(jtag.reset),
            jtag.tdo.eq(cpu.jtag_tdo),
        ]

        # The CPU's debug transport implements the crossing between TCK and its system clock.
        # Keep an alias for timing constraints without depending on a target's CRG layout.
        debug_sys_clk = Signal()
        self.comb += debug_sys_clk.eq(ClockSignal(clock_domain))
        self.platform.add_period_constraint(jtag.tck, 1e9/clk_freq)
        self.platform.add_false_path_constraints(debug_sys_clk, jtag.tck)
        self.add_config("CPU_JTAG_DEBUG_CHAIN", chain)
        self.add_config("CPU_JTAG_DEBUG_CLK_FREQ", int(clk_freq))

    # Add CPU SWD Debug ----------------------------------------------------------------------------
    def add_cpu_swd_debug(self, pads=None, clk_freq=10e6, clock_domain="sys"):
        """Connect CPU debug to an external SWD probe (SWCLK/SWDIO pins).

        The CPU supplies its debug module and the crossing from SWCLK to its system clock.
        ``clk_freq`` is the maximum probe SWCLK frequency used for timing analysis.
        """
        cpu = getattr(self, "cpu", None)
        if not callable(getattr(cpu, "add_swd", None)) or not hasattr(cpu, "swd_clk"):
            self.logger.error("CPU SWD debug requires a CPU with an SWD debug transport "
                              "(ex: vexriscv_smp with --with-swd-debug).")
            raise SoCError()
        if not math.isfinite(clk_freq) or clk_freq <= 0:
            raise ValueError("CPU SWD debug clock frequency must be finite and positive.")
        if pads is None:
            pads = self.platform.request("swd")
        cpu.add_swd(pads)

        # SWCLK is driven (and gated) by the probe; asynchronous to the system clock.
        debug_sys_clk = Signal()
        self.comb += debug_sys_clk.eq(ClockSignal(clock_domain))
        self.platform.add_period_constraint(pads.swclk, 1e9/clk_freq)
        self.platform.add_false_path_constraints(debug_sys_clk, pads.swclk)
        self.add_config("CPU_SWD_DEBUG_CLK_FREQ", int(clk_freq))

    # Add JTAGBone ---------------------------------------------------------------------------------
    def add_jtagbone(self, name="jtagbone", chain=1):
        # Imports.
        from litex.soc.cores import uart
        from litex.soc.cores.jtag import JTAGPHY

        # Check if JTAGBone is supported (SPI only device or no user access).
        if not self.platform.jtag_support:
            self.logger.error("{} {} on {} device.".format(
                colorer("JTAGBone"),
                colorer("not supported", color="red"),
                colorer(self.platform.device)
            ))
            raise SoCError()

        # Core.
        self.check_if_exists(name)
        jtagbone_phy = JTAGPHY(device=self.platform.device, chain=chain, platform=self.platform)
        jtagbone = uart.UARTBone(
            phy           = jtagbone_phy,
            clk_freq      = self.sys_clk_freq,
            address_width = self.bus.address_width
        )
        self.add_module(name=name,          module=jtagbone)
        self.bus.add_master(name=name, master=jtagbone.wishbone)

    # Add SDRAM ------------------------------------------------------------------------------------
    def add_sdram(self, name="sdram", phy=None, module=None, origin=None, size=None,
        with_bist               = False,
        with_soc_interconnect   = True,
        l2_cache_size           = 8192,
        l2_cache_min_data_width = 128,
        l2_cache_reverse        = False,
        l2_cache_full_memory_we = True,
        l2_cache_bursting       = False,
        l2_cache_refill_bypass  = False,
        **kwargs):

        # Checks.
        if phy is None:
            self.logger.error("SDRAM requires {}.".format(colorer("phy", color="red")))
            raise SoCError()
        if module is None:
            self.logger.error("SDRAM requires {}.".format(colorer("module", color="red")))
            raise SoCError()

        # An explicit origin overrides the default SoC map, but not a CPU's fixed mapping.
        if with_soc_interconnect:
            from litex.soc.cores.cpu import CPUNone
            cpu = getattr(self, "cpu", None)
            cpu_origin = getattr(cpu, "mem_map", {}).get("main_ram", None)
            if (origin is not None and cpu_origin is not None and
                not isinstance(cpu, CPUNone) and origin != cpu_origin):
                self.logger.error("SDRAM origin 0x{:x} conflicts with CPU main_ram mapping 0x{:x}.".format(
                    origin, cpu_origin))
                raise SoCError()
            if origin is None:
                origin = self.mem_map.get("main_ram", None)

        # Imports.
        from litedram.common import LiteDRAMNativePort
        from litedram.core import LiteDRAMCore
        from litedram.frontend.wishbone import LiteDRAMWishbone2Native
        from litedram.frontend.axi import LiteDRAMAXI2Native
        from litedram.frontend.bist import  LiteDRAMBISTGenerator, LiteDRAMBISTChecker

        # LiteDRAM core.
        self.check_if_exists(name)
        sdram = LiteDRAMCore(
            phy             = phy,
            geom_settings   = module.geom_settings,
            timing_settings = module.timing_settings,
            clk_freq        = self.sys_clk_freq,
            **kwargs)
        self.add_module(name=name, module=sdram)

        # Save SPD data to be able to verify it at runtime.
        if hasattr(module, "_spd_data"):
            # Pack the data into words of bus width.
            bytes_per_word = self.bus.data_width // 8
            mem = [0] * math.ceil(len(module._spd_data) / bytes_per_word)
            for i in range(len(mem)):
                for offset in range(bytes_per_word):
                    mem[i] <<= 8
                    if self.cpu.endianness == "little":
                        offset = bytes_per_word - 1 - offset
                    spd_byte = i * bytes_per_word + offset
                    if spd_byte < len(module._spd_data):
                        mem[i] |= module._spd_data[spd_byte]
            self.add_rom(
                name     = f"{name}_spd",
                origin   = self.mem_map.get(f"{name}_spd", None),
                size     = len(module._spd_data),
                contents = mem,
            )

        # LiteDRAM BIST.
        if with_bist:
            sdram_generator = LiteDRAMBISTGenerator(sdram.crossbar.get_port())
            sdram_checker   = LiteDRAMBISTChecker(  sdram.crossbar.get_port())
            self.add_module(name=f"{name}_generator", module=sdram_generator)
            self.add_module(name=f"{name}_checker",   module=sdram_checker)

        if not with_soc_interconnect: return

        # Compute/Check SDRAM size.
        sdram_size = 2**(module.geom_settings.bankbits +
                         module.geom_settings.rowbits +
                         module.geom_settings.colbits)*sdram.controller.settings.phy.nranks*sdram.controller.settings.phy.databits//8 # Controller view (64 bits per beat with DFI ECC).
        if size is not None:
            sdram_size = min(sdram_size, size)

        # Add SDRAM region.
        main_ram_region = SoCRegion(
            origin = origin,
            size   = sdram_size,
            mode   = "rwx")
        self.bus.add_region("main_ram", main_ram_region)

        # Add CPU's direct memory buses (if not already declared) ----------------------------------
        if hasattr(self.cpu, "check_sdram"):
            self.cpu.check_sdram(
                phy        = phy,
                data_width = sdram.crossbar.controller.data_width,
            )
        if hasattr(self.cpu, "add_memory_buses"):
            self.cpu.add_memory_buses(
                address_width = 32,
                data_width    = sdram.crossbar.controller.data_width
            )

        # Connect CPU's direct memory buses to LiteDRAM --------------------------------------------
        if len(self.cpu.memory_buses):
            # When CPU has at least a direct memory bus, connect them directly to LiteDRAM.
            for mem_bus in self.cpu.memory_buses:
                # Request a LiteDRAM native port.
                port = sdram.crossbar.get_port()
                port.data_width = 2**int(math.log2(port.data_width)) # Round to nearest power of 2.

                # Check if bus is an AXI bus and connect it.
                if isinstance(mem_bus, axi.AXIInterface):
                    data_width_ratio = int(port.data_width/mem_bus.data_width)
                    if data_width_ratio != 1:
                        self.logger.warning("Converting MemBus({}) data width to LiteDRAM({}).".format(
                            colorer(mem_bus.data_width, color="yellow"),
                            colorer(port.data_width,    color="yellow")))
                    # If same data_width, connect it directly.
                    if data_width_ratio == 1:
                        self.submodules += LiteDRAMAXI2Native(
                            axi          = mem_bus,
                            port         = port,
                            base_address = self.bus.regions["main_ram"].origin
                        )
                    # UpConvert.
                    elif data_width_ratio > 1:
                        axi_port = axi.AXIInterface(
                            data_width = port.data_width,
                            id_width   = len(mem_bus.aw.id),
                        )
                        self.submodules += axi.AXIUpConverter(
                            axi_from = mem_bus,
                            axi_to   = axi_port,
                        )
                        self.submodules += LiteDRAMAXI2Native(
                            axi          = axi_port,
                            port         = port,
                            base_address = self.bus.regions["main_ram"].origin
                        )
                    # DownConvert.
                    else:
                        axi_port = axi.AXIInterface(
                            data_width = port.data_width,
                            id_width   = len(mem_bus.aw.id),
                        )
                        self.submodules += axi.AXIDownConverter(
                            axi_from = mem_bus,
                            axi_to   = axi_port,
                        )
                        self.submodules += LiteDRAMAXI2Native(
                            axi          = axi_port,
                            port         = port,
                            base_address = self.bus.regions["main_ram"].origin
                        )

                # Check if bus is a Native bus and connect it.
                if isinstance(mem_bus, LiteDRAMNativePort):
                    # If same data_width, connect it directly.
                    if port.data_width == mem_bus.data_width:
                        self.comb += mem_bus.cmd.connect(port.cmd)
                        self.comb += mem_bus.wdata.connect(port.wdata)
                        self.comb += port.rdata.connect(mem_bus.rdata)
                    # Else raise Error.
                    else:
                        self.logger.error("CPU memory bus type {} with data width {} is {} for LiteDRAM native port width {}.".format(
                            colorer(type(mem_bus).__name__),
                            colorer(mem_bus.data_width),
                            colorer("not supported", color="red"),
                            colorer(port.data_width)))
                        raise SoCError()

        # Connect Main bus to LiteDRAM (with optional L2 Cache) ------------------------------------
        connect_main_bus_to_dram = (
            # No memory buses.
            (not len(self.cpu.memory_buses)) or
            # Memory buses but no DMA bus.
            (len(self.cpu.memory_buses) and not hasattr(self.cpu, "dma_bus"))
        )
        if connect_main_bus_to_dram:
            # Request a LiteDRAM native port.
            port = sdram.crossbar.get_port()
            port.data_width = 2**int(math.log2(port.data_width)) # Round to nearest power of 2.

            # Create Wishbone Slave.
            wb_sdram = wishbone.Interface(data_width=self.bus.data_width, address_width=32, addressing="word")
            self.bus.add_slave(name="main_ram", slave=wb_sdram)

            # L2 Cache
            if l2_cache_size != 0:
                # Insert L2 cache inbetween Wishbone bus and LiteDRAM
                l2_cache_size = max(l2_cache_size, int(2*port.data_width/8)) # Use minimal size if lower
                l2_cache_size = 2**int(math.log2(l2_cache_size))                  # Round to nearest power of 2
                l2_cache_data_width = max(port.data_width, l2_cache_min_data_width)
                l2_cache = wishbone.Cache(
                    cachesize          = l2_cache_size//4,
                    master             = wb_sdram,
                    slave              = wishbone.Interface(data_width=l2_cache_data_width, address_width=32, addressing="word"),
                    reverse            = l2_cache_reverse,
                    with_bursting      = l2_cache_bursting,
                    with_refill_bypass = l2_cache_refill_bypass)
                if l2_cache_full_memory_we:
                    l2_cache = FullMemoryWE()(l2_cache)
                self.add_module(name="l2_cache" if not hasattr(self, "l2_cache") else f"{name}_l2_cache", module=l2_cache)
                litedram_wb = l2_cache.slave
                self._declare_l2_cache("main_ram", l2_cache_size)
            else:
                litedram_wb = wishbone.Interface(data_width=port.data_width, address_width=32, addressing="word")
                self.submodules += wishbone.Converter(wb_sdram, litedram_wb)

            # Wishbone Slave <--> LiteDRAM bridge.
            self.wishbone_bridge = LiteDRAMWishbone2Native(
                wishbone     = litedram_wb,
                port         = port,
                base_address = self.bus.regions["main_ram"].origin
            )

    # Add Ethernet ---------------------------------------------------------------------------------
    def add_ethernet(self, name="ethmac", phy=None, phy_cd=None, dynamic_ip=False, with_dhcp=False, software_debug=False,
        data_width              = 8,
        nrxslots                = 2, rxslots_read_only  = True,
        ntxslots                = 2, txslots_write_only = False,
        full_memory_we          = False,
        with_timestamp          = False,
        with_ptp                = False,
        ptp_name                = "ethptp",
        with_timing_constraints = True,
        local_ip                = None,
        remote_ip               = None,
        mac_address             = None):
        if phy is None:
            self.logger.error("Ethernet requires {}.".format(
                colorer("phy", color="red")))
            raise SoCError()
        if with_timestamp and with_ptp:
            self.logger.error("Ethernet {} and {} are mutually exclusive.".format(
                colorer("with_timestamp", color="red"),
                colorer("with_ptp",       color="red")))
            raise SoCError()
        if with_timestamp and not hasattr(self, "timer0"):
            self.logger.error("Ethernet timestamping requires {}.".format(
                colorer("timer0", color="red")))
            raise SoCError()
        if with_timestamp and not hasattr(self.timer0, "add_uptime"):
            self.logger.error("Ethernet timestamping requires {} to expose {}.".format(
                colorer("timer0", color="red"),
                colorer("add_uptime", color="red")))
            raise SoCError()

        # Imports
        from liteeth.mac import LiteEthMAC

        # MAC.
        if data_width not in [8, 32, 64]:
            self.logger.error("Ethernet {} {}: must be 8, 32 or 64.".format(
                colorer("data_width"), colorer(data_width, color="red")))
            raise SoCError()
        with_sys_datapath = (data_width == 32)
        self.check_if_exists(name)
        if with_timestamp:
            self.timer0.add_uptime()
        timestamp = None if not with_timestamp else self.timer0.uptime_cycles
        if with_ptp:
            # PTP Hardware Clock, for a software PTP stack: set/adjusted through CSRs, it
            # timestamps the frames when they enter/leave their slot.
            from liteeth.core.ptp.clock import LiteEthPTPClock
            self.check_if_exists(ptp_name)
            ethptp = LiteEthPTPClock(self.sys_clk_freq)
            self.add_module(name=ptp_name, module=ethptp)
            timestamp = ethptp.time
        ethmac = LiteEthMAC(
            phy               = phy,
            dw                = {8: 32, 32: 32, 64: 64}[data_width],
            interface         = "wishbone",
            endianness        = self.cpu.endianness,
            nrxslots          = nrxslots, rxslots_read_only  = rxslots_read_only,
            ntxslots          = ntxslots, txslots_write_only = txslots_write_only,
            timestamp         = timestamp,
            full_memory_we    = full_memory_we,
            with_preamble_crc = not software_debug,
            with_sys_datapath = with_sys_datapath)
        if not with_sys_datapath:
            # Use PHY's eth_tx/eth_rx clock domains.
            if phy_cd is None:
                eth_tx_clk_name = getattr(phy, "crg", phy).cd_eth_tx.name
                eth_rx_clk_name = getattr(phy, "crg", phy).cd_eth_rx.name
            else:
                eth_tx_clk_name = phy_cd + "_tx"
                eth_rx_clk_name = phy_cd + "_rx"
            ethmac = ClockDomainsRenamer({
                "eth_tx": eth_tx_clk_name,
                "eth_rx": eth_rx_clk_name})(ethmac)
        self.add_module(name=name, module=ethmac)

        # Compute Regions size and add it to the SoC.
        ethmac_rx_region_size = ethmac.rx_slots.constant*ethmac.slot_size.constant
        ethmac_tx_region_size = ethmac.tx_slots.constant*ethmac.slot_size.constant
        ethmac_region_size    = ethmac_rx_region_size + ethmac_tx_region_size
        self.bus.add_region(name, SoCRegion(
            origin = self.mem_map.get(name, None),
            size   = ethmac_region_size,
            linker = True,
            cached = False,
        ))
        ethmac_rx_region = SoCRegion(
            origin = self.bus.regions[name].origin + 0,
            size   = ethmac_rx_region_size,
            mode= "r" if rxslots_read_only else "rw",
            linker = False,
            cached = False,
        )
        self.bus.add_slave(name=f"{name}_rx", slave=ethmac.bus_rx, region=ethmac_rx_region)
        ethmac_tx_region = SoCRegion(
            origin = self.bus.regions[name].origin + ethmac_rx_region_size,
            size   = ethmac_tx_region_size,
            mode   = "w" if txslots_write_only else "rw",
            linker = False,
            cached = False,
        )
        self.bus.add_slave(name=f"{name}_tx", slave=ethmac.bus_tx, region=ethmac_tx_region)

        # Add IRQs (if enabled).
        if self.irq.enabled:
            self.irq.add(name, use_loc_if_exists=True)

        # Dynamic IP/DHCP (if enabled).
        if with_dhcp:
            dynamic_ip = True

        if dynamic_ip:
            if local_ip is not None:
                self.logger.error("Ethernet {} cannot be used with {}.".format(
                    colorer("local_ip"), colorer("dynamic_ip", color="red")))
                raise SoCError()
            self.add_constant("ETH_DYNAMIC_IP")

        if with_dhcp:
            self.add_constant("ETH_UDP_BROADCAST")
            self.add_constant("ETH_WITH_DHCP")

        # Local/Remote IP Configuration (optional).
        if local_ip:
            add_ip_address_constants(self, "LOCALIP", local_ip)
        if remote_ip:
            add_ip_address_constants(self, "REMOTEIP", remote_ip)
        if mac_address:
            add_mac_address_constants(self, "MACADDR", mac_address)
        

        # Software Debug
        if software_debug:
            self.add_constant("ETH_UDP_TX_DEBUG")
            self.add_constant("ETH_UDP_RX_DEBUG")

        # Timing constraints
        if with_timing_constraints:
            self.add_ethernet_timing_constraints(phy)

    # Add Ethernet timing constraints --------------------------------------------------------------
    def add_ethernet_timing_constraints(self, phy):
        # Imports.
        from liteeth.phy.model import LiteEthPHYModel

        # Simulation models have no clocks to constrain.
        if isinstance(phy, LiteEthPHYModel) or getattr(phy, "model", False):
            return

        # Transceiver PHYs declaring their output clocks' rate (LiteEth's UltraScale 1000BASE-X/
        # 2500BASE-X): constrain the transceiver's outputs, so the eth_tx/eth_rx clocks and their
        # half-rate clocks (the transceiver's user clocks) are all derived from the same clock.
        # A period on eth_tx/eth_rx alone leaves the half-rate clocks derived from the reference
        # clock; when that is not an exact multiple (a reference clock from the fabric), the
        # paths between the two get a requirement of a few ps.
        if getattr(phy, "txoutclk_freq", None) is not None:
            crg = getattr(phy, "crg", phy)
            # No keep: a dont_touch on these nets would stop Vivado from inserting the BUFG_GT_SYNCs
            # the BUFG_GTs need (their CE/CLR then cannot be routed).
            self.platform.add_period_constraint(phy.txoutclk, 1e9/phy.txoutclk_freq, keep=False)
            self.platform.add_period_constraint(phy.rxoutclk, 1e9/phy.rxoutclk_freq, keep=False)
            tx_clks = [phy.txoutclk, crg.cd_eth_tx.clk] + ([crg.cd_eth_tx_half.clk] if hasattr(crg, "cd_eth_tx_half") else [])
            rx_clks = [phy.rxoutclk, crg.cd_eth_rx.clk] + ([crg.cd_eth_rx_half.clk] if hasattr(crg, "cd_eth_rx_half") else [])
            # sys, the TX clocks and the RX clocks are asynchronous to each other; the clocks of
            # one direction (transceiver output, full and half rate) stay related. The transceiver
            # outputs are included for the logic they clock directly (the reset synchronizers of the
            # 7-Series PHYs' PLLs/MMCMs), still without keep.
            def add_false_path(clk0, clk1):
                if any(clk is phy.txoutclk or clk is phy.rxoutclk for clk in (clk0, clk1)):
                    self.platform.toolchain.add_false_path_constraint(self.platform, clk0, clk1, keep=False)
                else:
                    self.platform.add_false_path_constraint(clk0, clk1)
            for clk in tx_clks + rx_clks:
                add_false_path(self.crg.cd_sys.clk, clk)
            for tx_clk in tx_clks:
                for rx_clk in rx_clks:
                    add_false_path(tx_clk, rx_clk)
            return

        eth_rx_clk = getattr(phy, "crg", phy).cd_eth_rx.clk
        eth_tx_clk = getattr(phy, "crg", phy).cd_eth_tx.clk
        self.platform.add_period_constraint(eth_rx_clk, 1e9/phy.rx_clk_freq)
        if not eth_rx_clk is eth_tx_clk:
            self.platform.add_period_constraint(eth_tx_clk, 1e9/phy.tx_clk_freq)
            self.platform.add_false_path_constraints(self.crg.cd_sys.clk, eth_rx_clk, eth_tx_clk)
        else:
            self.platform.add_false_path_constraints(self.crg.cd_sys.clk, eth_rx_clk)

    # Add Etherbone --------------------------------------------------------------------------------
    def add_etherbone(self, name="etherbone", phy=None, phy_cd=None, data_width=8,
        mac_address             = 0x10e2d5000000,
        ip_address              = "192.168.1.50",
        arp_entries             = 1,
        udp_port                = 1234,
        buffer_depth            = 16,
        with_ip_broadcast       = True,
        with_timing_constraints = True,
        with_ethmac             = False,
        ethmac_address          = 0x10e2d5000001,
        ethmac_local_ip         = "192.168.1.51",
        ethmac_remote_ip        = "192.168.1.100",
        with_igmp               = False,
        igmp_groups             = None,
        igmp_interval           = 10,
        eth_mtu                 = None):
        if phy is None:
            self.logger.error("Etherbone requires {}.".format(
                colorer("phy", color="red")))
            raise SoCError()

        # Imports
        from liteeth.common import eth_mtu_default
        from liteeth.core import LiteEthUDPIPCore
        from liteeth.frontend.etherbone import LiteEthEtherbone

        # Core
        if data_width not in [8, 32, 64]:
            self.logger.error("Etherbone {} {}: must be 8, 32 or 64.".format(
                colorer("data_width"), colorer(data_width, color="red")))
            raise SoCError()
        with_sys_datapath = (data_width == 32)
        self.check_if_exists(f"ethcore_{name}")
        if not eth_mtu:
            eth_mtu = eth_mtu_default
        ethcore = LiteEthUDPIPCore(
            phy         = phy,
            mac_address = mac_address,
            ip_address  = ip_address,
            clk_freq    = self.clk_freq,
            arp_entries = arp_entries,
            dw          = data_width,
            with_ip_broadcast = with_ip_broadcast,
            with_sys_datapath = with_sys_datapath,
            with_igmp     = with_igmp,
            igmp_groups   = igmp_groups,
            igmp_interval = igmp_interval,
            interface   = {True :            "hybrid", False: "crossbar"}[with_ethmac],
            endianness  = {True : self.cpu.endianness, False:      "big"}[with_ethmac],
            eth_mtu     = eth_mtu,
        )
        # PHY's eth_tx/eth_rx clock domains (the core's eth_tx/eth_rx, at any data width: some PHYs
        # name them differently, ex eth0_tx/eth0_rx).
        if phy_cd is None:
            phy_crg = getattr(phy, "crg", phy)
            eth_tx_clk_name = getattr(getattr(phy_crg, "cd_eth_tx", None), "name", "eth_tx")
            eth_rx_clk_name = getattr(getattr(phy_crg, "cd_eth_rx", None), "name", "eth_rx")
        else:
            eth_tx_clk_name = phy_cd + "_tx"
            eth_rx_clk_name = phy_cd + "_rx"
        if not with_sys_datapath:
            # The core runs in the PHY's RX clock domain (its "sys", user ports included).
            ethcore_cd = {True: "sys", False: eth_rx_clk_name}[with_ethmac]
            ethcore = ClockDomainsRenamer({
                "eth_tx": eth_tx_clk_name,
                "eth_rx": eth_rx_clk_name,
                "sys"   : ethcore_cd,
            })(ethcore)
        else:
            ethcore_cd = "sys"
            if (eth_tx_clk_name, eth_rx_clk_name) != ("eth_tx", "eth_rx"):
                ethcore = ClockDomainsRenamer({
                    "eth_tx": eth_tx_clk_name,
                    "eth_rx": eth_rx_clk_name,
                })(ethcore)
        ethcore.cd = ethcore_cd
        self.add_module(name=f"ethcore_{name}", module=ethcore)

        # Etherbone clock domain: the sys clock under its own name, so that it is not renamed with
        # the core. UDP user ports for the SoC's sys clock domain use cd=name at any data width
        # (ex ethcore.udp.crossbar.get_port(port, dw, cd="etherbone")); cd="sys" is the core's own
        # clock domain (the PHY's RX clock domain at data_width=8).
        setattr(self, f"cd_{name}", ClockDomain(name))
        self.comb += getattr(self, f"cd_{name}").clk.eq(ClockSignal("sys"))
        self.comb += getattr(self, f"cd_{name}").rst.eq(ResetSignal("sys"))
        etherbone_cd = name if not with_sys_datapath else "sys"
        self.logger.info("Etherbone {}-bit core in {} clock domain, UDP user ports for sys: cd=\"{}\".".format(
            colorer(data_width), colorer(ethcore_cd), colorer(name)))

        # Etherbone
        self.check_if_exists(name)
        etherbone = LiteEthEtherbone(ethcore.udp, udp_port, buffer_depth=buffer_depth, cd=etherbone_cd)
        self.add_module(name=name, module=etherbone)
        self.bus.add_master(name=name, master=etherbone.wishbone.bus)

        # Timing constraints
        if with_timing_constraints:
            self.add_ethernet_timing_constraints(phy)

        # Ethernet MAC (CPU).
        if with_ethmac:
            if mac_address == ethmac_address:
                self.logger.error("Etherbone {} and {} must differ.".format(
                    colorer("mac_address"), colorer("ethmac_address", color="red")))
                raise SoCError()
            if ip_address == ethmac_local_ip:
                self.logger.error("Etherbone {} and {} must differ.".format(
                    colorer("ip_address"), colorer("ethmac_local_ip", color="red")))
                raise SoCError()

            self.check_if_exists("ethmac")
            ethcore.autocsr_exclude = {"mac"}
            # Software Interface.
            self.ethmac = ethmac = ethcore.mac
            ethmac_rx_region_size = ethmac.rx_slots.constant*ethmac.slot_size.constant
            ethmac_tx_region_size = ethmac.tx_slots.constant*ethmac.slot_size.constant
            ethmac_region_size    = ethmac_rx_region_size + ethmac_tx_region_size
            self.bus.add_region("ethmac", SoCRegion(
                origin = self.mem_map.get("ethmac", None),
                size   = ethmac_region_size,
                linker = True,
                cached = False,
            ))
            ethmac_rx_region = SoCRegion(
                origin = self.bus.regions["ethmac"].origin + 0,
                size   = ethmac_rx_region_size,
                mode   = "r",
                linker = False,
                cached = False,
            )
            self.bus.add_slave(name=f"ethmac_rx", slave=ethmac.bus_rx, region=ethmac_rx_region)
            ethmac_tx_region = SoCRegion(
                origin = self.bus.regions["ethmac"].origin + ethmac_rx_region_size,
                size   = ethmac_tx_region_size,
                linker = False,
                cached = False,
            )
            self.bus.add_slave(name=f"ethmac_tx", slave=ethmac.bus_tx, region=ethmac_tx_region)

            # Add IRQs (if enabled).
            if self.irq.enabled:
                self.irq.add("ethmac", use_loc_if_exists=True)

            self.add_constant("ETH_PHY_NO_RESET") # Disable reset from BIOS to avoid disabling Hardware Interface.

            add_ip_address_constants(self,  "LOCALIP",  ethmac_local_ip)
            add_ip_address_constants(self,  "REMOTEIP", ethmac_remote_ip)
            add_mac_address_constants(self, "MACADDR",  ethmac_address)

    # Add I2C Master -------------------------------------------------------------------------------
    def add_i2c_master(self, name="i2cmaster", pads=None, clk_freq=None, **kwargs):
        # Imports.
        from litei2c import LiteI2C

        # Clock frequency: the SCL dividers use the frequency of the clock_domain of the core.
        clock_domain = kwargs.get("clock_domain", "sys")
        if clk_freq is None:
            if clock_domain != "sys":
                self.logger.error("I2C Master {}: {} required with clock_domain {}.".format(
                    colorer(name),
                    colorer("clk_freq", color="red"),
                    colorer(clock_domain)))
                raise SoCError()
            clk_freq = self.sys_clk_freq

        if "with_irq" not in kwargs and self.irq.enabled and name in self.irq.locs.keys():
            # If IRQ is enabled, use with_irq.
            kwargs["with_irq"] = True

        # Core.
        self.check_if_exists(name)
        if pads is None:
            pads = self.platform.request(name)
        i2c = LiteI2C(clk_freq, pads=pads, **kwargs)
        self.add_module(name=name, module=i2c)

        if hasattr(i2c, "ev") and self.irq.enabled:
            self.irq.add(name, use_loc_if_exists=True)

    # Add SPI Master --------------------------------------------------------------------------------
    def add_spi_master(self, name="spimaster", pads=None, data_width=8, spi_clk_freq=1e6, with_clk_divider=True, **kwargs):
        spi_clk_freq = int(spi_clk_freq)
        if spi_clk_freq <= 0:
            self.logger.error("SPI Master {} {}: must be positive.".format(
                colorer("spi_clk_freq"), colorer(spi_clk_freq, color="red")))
            raise SoCError()

        # Imports.
        from litex.soc.cores.spi import SPIMaster

        self.check_if_exists(f"{name}")

        if pads is None:
            pads = self.platform.request(name)

        spim = SPIMaster(pads, data_width, self.sys_clk_freq, spi_clk_freq, **kwargs)

        if with_clk_divider:
            spim.add_clk_divider()

        self.add_module(name=f"{name}", module=spim)

        self.add_constant(f"{name}_FREQUENCY",     spi_clk_freq)
        self.add_constant(f"{name}_DATA_WIDTH",     data_width)
        self.add_constant(f"{name}_MAX_CS",    len(pads.cs_n))

    # SPI Flash/RAM clock frequency ----------------------------------------------------------------
    def _get_spi_rate_clk_freq(self, name, rate, clk_freq, kwargs):
        # LiteSPI 1:2 PHYs without a clock divider (no default_divisor parameter, LiteSPI before
        # litex-hub/litespi#136): SCK runs at the PHY clock (sys when the PHY is in the sys clock
        # domain), whatever the requested clk_freq. With the divider, SCK is sys/default_divisor.
        if rate != "1:2":
            return clk_freq
        from litespi.phy.generic_ddr import LiteSPIDDRPHYCore
        if "default_divisor" in inspect.signature(LiteSPIDDRPHYCore.__init__).parameters:
            return clk_freq
        if kwargs.get("clock_domain", "sys") == "sys":
            if clk_freq < self.sys_clk_freq:
                self.logger.warning("{} at rate 1:2 has no clock divider: SCK runs at {} ({:.2f} MHz), not at {} ({:.2f} MHz).".format(
                    colorer(name),
                    colorer("sys_clk_freq"),
                    self.sys_clk_freq/1e6,
                    colorer("clk_freq"),
                    clk_freq/1e6))
            clk_freq = int(self.sys_clk_freq)
        return clk_freq

    # Add SPI Flash --------------------------------------------------------------------------------
    def add_spi_flash(self, name="spiflash", mode="4x", clk_freq=20e6, module=None, phy=None, rate="1:1", software_debug=False, number=None, **kwargs):
        # Checks/Parameters.
        if mode not in ["1x", "4x"]:
            self.logger.error("SPI {} {}: must be \"1x\" or \"4x\".".format(
                colorer("mode"), colorer(mode, color="red")))
            raise SoCError()
        if clk_freq <= 0:
            self.logger.error("SPI {} {}: must be positive.".format(
                colorer("clk_freq"), colorer(clk_freq, color="red")))
            raise SoCError()
        if phy is None and module is None:
            self.logger.error("SPI flash requires {} when no PHY is provided.".format(
                colorer("module", color="red")))
            raise SoCError()

        # Imports.
        from litespi import LiteSPI
        from litespi.phy.generic import LiteSPIPHY
        from litespi.opcodes import SpiNorFlashOpCodes

        # Parameters.
        default_divisor = math.ceil(self.sys_clk_freq/clk_freq)
        if rate == "1:1":
            default_divisor += default_divisor % 2 # Round up to nearest even number.
        clk_freq        = int(self.sys_clk_freq/default_divisor)
        clk_freq        = self._get_spi_rate_clk_freq(name, rate, clk_freq, kwargs)

        if "master_with_irq" not in kwargs and self.irq.enabled and name in self.irq.locs.keys():
            # If IRQ is enabled, use master_with_irq.
            kwargs["master_with_irq"] = True

        # PHY.
        spiflash_phy = phy
        if spiflash_phy is None:
            spiflash_pads = self.platform.request(name if mode == "1x" else name + mode, number=number)
            spiflash_phy = LiteSPIPHY(spiflash_pads, module, device=self.platform.device, default_divisor=default_divisor, rate=rate, **kwargs)

        # Core.
        self.check_if_exists(name)
        spiflash = LiteSPI(spiflash_phy, mmap_endianness=self.cpu.endianness, **kwargs)
        spiflash.add_module(name="phy", module=spiflash_phy)
        self.add_module(name=name, module=spiflash)

        if hasattr(spiflash, "mmap"):
            if module is None:
                self.logger.error("SPI flash memory mapping requires {}.".format(
                    colorer("module", color="red")))
                raise SoCError()
            spiflash_region = SoCRegion(origin=self.mem_map.get(name, None), size=module.total_size, mode=spiflash.bus.mode + "x")
            self.bus.add_slave(name=name, slave=spiflash.bus, region=spiflash_region, strip_origin=True)

        if hasattr(spiflash, "ev") and self.irq.enabled:
            self.irq.add(name, use_loc_if_exists=True)

        # Constants.
        self.add_constant(f"{name}_PHY_FREQUENCY",     clk_freq)
        if module is not None:
            self.add_constant(f"{name}_PHY_MIN_DIVISOR",   2 if rate == "1:1" else 1)
            self.add_constant(f"{name}_MODULE_NAME",       module.name)
            self.add_constant(f"{name}_MODULE_TOTAL_SIZE", module.total_size)
            self.add_constant(f"{name}_MODULE_PAGE_SIZE",  module.page_size)
            # 4-byte address Page Program (PP_1_1_1_4B) on modules above 16 MiB that list it, else
            # 3-byte address Page Program (only reaches the first 16 MiB).
            program_addr_bits = 24
            if module.total_size > 2**24 and SpiNorFlashOpCodes.PP_1_1_1_4B in module.supported_opcodes:
                program_addr_bits = 32
            self.add_constant(f"{name}_MODULE_PROGRAM_ADDR_BITS", program_addr_bits)
            erase_opcode    = getattr(module, "erase_opcode", None)
            erase_size      = getattr(module, "erase_size", None)
            erase_addr_bits = getattr(module, "erase_addr_bits", None)
            if None not in [erase_opcode, erase_size, erase_addr_bits]:
                self.add_constant(f"{name}_MODULE_ERASE_OPCODE",    erase_opcode.code)
                self.add_constant(f"{name}_MODULE_ERASE_SIZE",      erase_size)
                self.add_constant(f"{name}_MODULE_ERASE_ADDR_BITS", erase_addr_bits)
            if mode in [ "4x" ]:
                if module.bus_width >= 4 and SpiNorFlashOpCodes.READ_1_1_4 in module.supported_opcodes:
                    self.add_constant(f"{name}_MODULE_QUAD_CAPABLE")
                    quad_enable = getattr(module, "quad_enable", None)
                    if quad_enable is not None:
                        self.add_constant(f"{name}_MODULE_QUAD_ENABLE_{quad_enable.upper()}")
                if module.cmd_width >= 4 and SpiNorFlashOpCodes.READ_4_4_4 in module.supported_opcodes:
                    self.add_constant(f"{name}_MODULE_QPI_CAPABLE")
        if software_debug:
            self.add_constant(f"{name}_DEBUG")

    # Add SPI RAM --------------------------------------------------------------------------------
    def add_spi_ram(self, name="spiram", mode="4x", clk_freq=20e6, module=None, phy=None, rate="1:1", software_debug=False,
        number=None,
        l2_cache_size           = 8192,
        l2_cache_reverse        = False,
        l2_cache_full_memory_we = True,
        **kwargs):
        # Checks/Parameters.
        if mode not in ["1x", "4x"]:
            self.logger.error("SPI {} {}: must be \"1x\" or \"4x\".".format(
                colorer("mode"), colorer(mode, color="red")))
            raise SoCError()
        if clk_freq <= 0:
            self.logger.error("SPI {} {}: must be positive.".format(
                colorer("clk_freq"), colorer(clk_freq, color="red")))
            raise SoCError()
        if module is None:
            self.logger.error("SPI RAM requires {}.".format(
                colorer("module", color="red")))
            raise SoCError()

        # Imports.
        from litespi import LiteSPI
        from litespi.phy.generic import LiteSPIPHY
        from litespi.opcodes import SpiNorFlashOpCodes

        # Parameters.
        default_divisor = math.ceil(self.sys_clk_freq/clk_freq)
        if rate == "1:1":
            default_divisor += default_divisor % 2 # Round up to nearest even number.
        clk_freq        = int(self.sys_clk_freq/default_divisor)
        clk_freq        = self._get_spi_rate_clk_freq(name, rate, clk_freq, kwargs)

        if "master_with_irq" not in kwargs and self.irq.enabled and name in self.irq.locs.keys():
            # If IRQ is enabled, use master_with_irq.
            kwargs["master_with_irq"] = True

        # PHY.
        spiram_phy = phy
        if spiram_phy is None:
            spiram_pads = self.platform.request(name if mode == "1x" else name + mode, number=number)
            spiram_phy = LiteSPIPHY(spiram_pads, module, device=self.platform.device, default_divisor=default_divisor, rate=rate, **kwargs)

        # Core.
        self.check_if_exists(name)
        spiram = LiteSPI(spiram_phy, mmap_endianness=self.cpu.endianness, with_mmap_write=True, **kwargs)
        spiram.add_module(name="phy", module=spiram_phy)
        self.add_module(name=name, module=spiram)
        spiram_region = SoCRegion(origin=self.mem_map.get(name, None), size=module.total_size, mode="rwx")
        
        # Create Wishbone Slave.
        wb_spiram = wishbone.Interface(data_width=32, address_width=32, addressing="word")
        self.bus.add_slave(name=name, slave=wb_spiram, region=spiram_region, strip_origin=True)
        
        # L2 Cache
        if l2_cache_size != 0:
            # Insert L2 cache inbetween Wishbone bus and LiteSPI
            l2_cache_size = max(l2_cache_size, int(2*32/8))              # Use minimal size if lower
            l2_cache_size = 2**int(math.log2(l2_cache_size))                  # Round to nearest power of 2
            l2_cache = wishbone.Cache(
                cachesize = l2_cache_size//4,
                master    = wb_spiram,
                slave     = spiram.bus,
                reverse   = l2_cache_reverse)
            if l2_cache_full_memory_we:
                l2_cache = FullMemoryWE()(l2_cache)
            self.add_module(name="l2_cache" if not hasattr(self, "l2_cache") else f"{name}_l2_cache", module=l2_cache)
            self._declare_l2_cache(name, l2_cache_size)
        else:
            self.submodules += wishbone.Converter(wb_spiram, spiram.bus)

        if hasattr(spiram, "ev") and self.irq.enabled:
            self.irq.add(name, use_loc_if_exists=True)

        # Constants.
        self.add_constant(f"{name}_PHY_FREQUENCY",     clk_freq)
        self.add_constant(f"{name}_PHY_MIN_DIVISOR",   2 if rate == "1:1" else 1)
        self.add_constant(f"{name}_MODULE_NAME",       module.name)
        self.add_constant(f"{name}_MODULE_TOTAL_SIZE", module.total_size)
        self.add_constant(f"{name}_MODULE_PAGE_SIZE",  module.page_size)
        if mode in [ "4x" ]:
            if module.bus_width >= 4 and SpiNorFlashOpCodes.READ_1_1_4 in module.supported_opcodes:
                self.add_constant(f"{name}_MODULE_QUAD_CAPABLE")
            if module.cmd_width >= 4 and SpiNorFlashOpCodes.READ_4_4_4 in module.supported_opcodes:
                self.add_constant(f"{name}_MODULE_QPI_CAPABLE")
        if software_debug:
            self.add_constant(f"{name}_DEBUG")

    # Add SPI SDCard -------------------------------------------------------------------------------
    def add_spi_sdcard(self, name="spisdcard", spi_clk_freq=400e3, with_tristate=False, software_debug=False):
        if spi_clk_freq <= 0:
            self.logger.error("SPI SDCard {} {}: must be positive.".format(
                colorer("spi_clk_freq"), colorer(spi_clk_freq, color="red")))
            raise SoCError()

        # Imports.
        from migen.fhdl.specials import Tristate
        from litex.soc.cores.spi import SPIMaster

        # Pads.
        spi_sdcard_pads = self.platform.request(name)
        if hasattr(spi_sdcard_pads, "rst"):
            self.comb += spi_sdcard_pads.rst.eq(0)

        # Tristate (Optional).
        if with_tristate:
            tristate = Signal()
            spi_sdcard_tristate_pads = spi_sdcard_pads
            spi_sdcard_pads          = Record([("clk", 1), ("cs_n", 1), ("mosi", 1), ("miso", 1)])
            self.specials += Tristate(spi_sdcard_tristate_pads.clk,  spi_sdcard_pads.clk,  ~tristate)
            self.specials += Tristate(spi_sdcard_tristate_pads.cs_n, spi_sdcard_pads.cs_n, ~tristate)
            self.specials += Tristate(spi_sdcard_tristate_pads.mosi, spi_sdcard_pads.mosi, ~tristate)
            self.comb += spi_sdcard_pads.miso.eq(spi_sdcard_tristate_pads.miso)

        # Core.
        self.check_if_exists(name)
        spisdcard = SPIMaster(
            pads         = spi_sdcard_pads,
            data_width   = 8,
            sys_clk_freq = self.sys_clk_freq,
            spi_clk_freq = spi_clk_freq,
        )
        spisdcard.add_clk_divider()
        self.add_module(name=name, module=spisdcard)

        # Debug.
        if software_debug:
            self.add_constant(f"{name}_DEBUG")

    # Add SDCard -----------------------------------------------------------------------------------
    def add_sdcard(self, name="sdcard", sdcard_name="sdcard", software_debug=False, **kwargs):
        mode = kwargs.get("mode", "read+write")
        if mode not in ["read", "write", "read+write"]:
            self.logger.error("SDCard {} {}: must be \"read\", \"write\" or \"read+write\".".format(
                colorer("mode"), colorer(mode, color="red")))
            raise SoCError()

        # Imports.
        from litesdcard.emulator import SDEmulator
        from litesdcard.phy import SDPHY
        from litesdcard.core import SDCore
        from litesdcard.frontend.dma import SDBlock2MemDMA, SDMem2BlockDMA

        class LiteSDCard(LiteXModule):
            def __init__(self, soc, name="sdcard", mode="read+write", use_emulator=False, emulator_size=None, emulator_image=None):
                # Emulator / Pads.
                if use_emulator:
                    emulator_kwargs = {}
                    if (emulator_size is not None) or (emulator_image is not None):
                        emulator_kwargs = dict(size=emulator_size, image=emulator_image) # Block-addressed store.
                    self.sdemulator = SDEmulator(soc.platform, **emulator_kwargs)
                    pads = self.sdemulator.pads
                else:
                    pads = soc.platform.request(name)

                # Core.
                self.phy = phy = SDPHY(pads, soc.platform.device, soc.sys_clk_freq, cmd_timeout=10e-1, data_timeout=10e-1)
                self.core = core = SDCore(phy)

                # Block2Mem DMA.
                if "read" in mode:
                    bus = wishbone.Interface(
                        data_width = soc.bus.data_width,
                        adr_width  = soc.bus.get_address_width(standard="wishbone", addressing="word"),
                        addressing = "word",
                        mode = "w",
                    )
                    self.block2mem = block2mem = SDBlock2MemDMA(bus=bus, endianness=soc.cpu.endianness)
                    self.comb += core.source.connect(block2mem.sink)
                    dma_bus = getattr(soc, "dma_bus", soc.bus)
                    dma_bus.add_master(name=f"{name}_block2mem", master=bus)

                # Mem2Block DMA.
                if "write" in mode:
                    bus = wishbone.Interface(
                        data_width = soc.bus.data_width,
                        adr_width  = soc.bus.get_address_width(standard="wishbone", addressing="word"),
                        addressing = "word",
                        mode = "r",
                    )
                    self.mem2block = mem2block = SDMem2BlockDMA(bus=bus, endianness=soc.cpu.endianness)
                    self.comb += mem2block.source.connect(core.sink)
                    dma_bus = getattr(soc, "dma_bus", soc.bus)
                    dma_bus.add_master(name=f"{name}_mem2block", master=bus)

                # Interrupts.
                self.ev = ev = EventManager()
                ev.card_detect = EventSourcePulse(description="SDCard has been ejected/inserted.")
                if "read" in mode:
                    ev.block2mem_dma = EventSourcePulse(description="Block2Mem DMA terminated.")
                if "write" in mode:
                    ev.mem2block_dma = EventSourcePulse(description="Mem2Block DMA terminated.")
                ev.data_done = EventSourceLevel(description="Transfer completed  (cmd and data).")
                ev.cmd_done  = EventSourceLevel(description="Command completed.")
                ev.finalize()
                if "read" in mode:
                    self.comb += ev.block2mem_dma.trigger.eq(block2mem.irq)
                if "write" in mode:
                    self.comb += ev.mem2block_dma.trigger.eq(mem2block.irq)
                self.comb += [
                    ev.card_detect.trigger.eq(phy.card_detect_irq),
                    ev.data_done.trigger.eq(core.data_event.fields.done),
                    ev.cmd_done.trigger.eq(core.cmd_event.fields.done)
                ]

        self.check_if_exists(name)
        sdcard = LiteSDCard(self, name=sdcard_name, **kwargs)
        self.add_module(name=name, module=sdcard)

        if self.irq.enabled:
            self.irq.add(name, use_loc_if_exists=True)

        # Debug.
        if software_debug:
            self.add_constant(f"{name}_DEBUG")

    # Add SATA -------------------------------------------------------------------------------------
    def add_sata(self, name="sata", phy=None, mode="read+write", with_identify=True, with_bist=False, with_irq=True):
        # Checks.
        if phy is None:
            self.logger.error("SATA requires {}.".format(
                colorer("phy", color="red")))
            raise SoCError()
        sata_clk_freqs = {
            "gen1":  75e6,
            "gen2": 150e6,
            "gen3": 300e6,
        }
        if getattr(phy, "gen", None) not in sata_clk_freqs:
            self.logger.error("SATA {} {}: must be \"gen1\", \"gen2\" or \"gen3\".".format(
                colorer("phy.gen"), colorer(getattr(phy, "gen", None), color="red")))
            raise SoCError()

        # Imports.
        from litesata.core                 import LiteSATACore
        from litesata.frontend.arbitration import LiteSATACrossbar
        from litesata.frontend.identify    import LiteSATAIdentify, LiteSATAIdentifyCSR
        from litesata.frontend.bist        import LiteSATABIST
        from litesata.frontend.dma         import LiteSATASector2MemDMA, LiteSATAMem2SectorDMA

        if mode not in ["read", "write", "read+write"]:
            self.logger.error("SATA {} {}: must be \"read\", \"write\" or \"read+write\".".format(
                colorer("mode"), colorer(mode, color="red")))
            raise SoCError()
        # sata_clk_freqs entries are the 16-bit PHY clocks (line_rate/20, 8b10b). The LiteSATA core
        # path is always 32-bit (independent of the SoC bus width) and runs in sys: sys_clk must be
        # >= the 32-bit SATA clock (37.5/75/150MHz for Gen1/2/3).
        # The sata_tx/sata_rx clocks run at the PHY data width (halved with a 32-bit PHY).
        phy_data_width   = getattr(getattr(phy, "phy", None), "data_width", 16)
        sata_clk_freq    = sata_clk_freqs[phy.gen]*16/phy_data_width
        required_sys_clk = sata_clk_freqs[phy.gen]/2
        if self.clk_freq < required_sys_clk:
            self.logger.error("SATA {} requires sys_clk_freq ({:.1f}MHz) >= {:.1f}MHz.".format(
                colorer(phy.gen, color="red"), self.clk_freq/1e6, required_sys_clk/1e6))
            raise SoCError()

        # Core.
        self.check_if_exists(f"{name}_core")
        sata_core = LiteSATACore(phy)
        self.add_module(name=f"{name}_core", module=sata_core)

        # Crossbar.
        self.check_if_exists(f"{name}_crossbar")
        sata_crossbar = LiteSATACrossbar(sata_core)
        self.add_module(name=f"{name}_crossbar", module=sata_crossbar)

        # BIST.
        if with_bist:
            sata_bist =  LiteSATABIST(sata_crossbar, with_csr=True)
            self.add_module(name=f"{name}_bist", module=sata_bist)

        # Identify.
        if with_identify:
            self.check_if_exists(f"{name}_identify")
            _sata_identify = LiteSATAIdentify(sata_crossbar.get_port())
            sata_identify  = LiteSATAIdentifyCSR(_sata_identify)
            self.add_module(name=f"{name}_identify", module=sata_identify)

        # Sector2Mem DMA.
        if "read" in mode:
            self.check_if_exists(f"{name}_sector2mem")
            bus = wishbone.Interface(
                data_width = self.bus.data_width,
                adr_width  = self.bus.get_address_width(standard="wishbone", addressing="word"),
                addressing = "word",
                mode       = "w",
            )
            sata_sector2mem = LiteSATASector2MemDMA(
               port       = sata_crossbar.get_port(),
               bus        = bus,
               endianness = self.cpu.endianness,
            )
            self.add_module(name=f"{name}_sector2mem", module=sata_sector2mem)
            dma_bus = getattr(self, "dma_bus", self.bus)
            dma_bus.add_master(name=f"{name}_sector2mem", master=bus)

        # Mem2Sector DMA.
        if "write" in mode:
            self.check_if_exists(f"{name}_mem2sector")
            bus = wishbone.Interface(
                data_width = self.bus.data_width,
                adr_width  = self.bus.get_address_width(standard="wishbone", addressing="word"),
                addressing = "word",
                mode       = "r",
            )
            sata_mem2sector = LiteSATAMem2SectorDMA(
               bus        = bus,
               port       = sata_crossbar.get_port(),
               endianness = self.cpu.endianness,
            )
            self.add_module(name=f"{name}_mem2sector", module=sata_mem2sector)
            dma_bus = getattr(self, "dma_bus", self.bus)
            dma_bus.add_master(name=f"{name}_mem2sector", master=bus)

        # Interrupts.
        if with_irq:
            self.check_if_exists(f"{name}_irq")
            sata_irq = EventManager()
            self.add_module(name=f"{name}_irq", module=sata_irq)
            if "read" in mode:
                sata_irq.sector2mem_dma = EventSourcePulse(description="Sector2Mem DMA terminated.")
            if "write" in mode:
                sata_irq.mem2sector_dma = EventSourcePulse(description="Mem2Sector DMA terminated.")
            sata_irq.finalize()
            if "read" in mode:
                self.comb += sata_irq.sector2mem_dma.trigger.eq(sata_sector2mem.irq)
            if "write" in mode:
                self.comb += sata_irq.mem2sector_dma.trigger.eq(sata_mem2sector.irq)
            if self.irq.enabled:
                self.irq.add(f"{name}_irq", use_loc_if_exists=True)

        # Timing constraints.
        self.platform.add_period_constraint(phy.crg.cd_sata_tx.clk, 1e9/sata_clk_freq)
        self.platform.add_period_constraint(phy.crg.cd_sata_rx.clk, 1e9/sata_clk_freq)
        self.platform.add_false_path_constraints(
            self.crg.cd_sys.clk,
            phy.crg.cd_sata_tx.clk,
            phy.crg.cd_sata_rx.clk,
        )

    # Add PCIe -------------------------------------------------------------------------------------
    def add_pcie(self, name="pcie", phy=None, ndmas=0, max_pending_requests=8, address_width=32, data_width=None,
        cmp_bufs_buffered             = True,
        cmp_bufs_shared               = False,
        with_dma_buffering            = True, dma_buffering_depth=1024,
        dma_writer_buffering_depth    = None,
        dma_reader_buffering_depth    = None,
        dma_buffering_depths          = None,
        dma_writer_buffering_depths   = None,
        dma_reader_buffering_depths   = None,
        with_dma_loopback             = True,
        with_dma_synchronizer         = False,
        with_dma_monitor              = False,
        with_dma_status               = False, status_width=32,
        with_dma_table                = True,
        dma_table_buffered            = False,
        with_msi                      = True, msi_type="msi", msi_width=32, msis=None,
        dma_name_prefix               = None,
        msi_name                      = None,
        map_dma_irqs                  = True,
        auto_map_msi_irqs             = True,
        with_ptm                      = False):
        csr_origin = self.mem_map.get("csr", None)
        if csr_origin is None and "csr" in self.bus.regions:
            csr_origin = self.bus.regions["csr"].origin
        if csr_origin is None:
            self.logger.error("PCIe requires CSR main-bus origin to be defined.")
            raise SoCError()

        # Imports
        from litepcie.phy.uspciephy import USPCIEPHY
        from litepcie.phy.usppciephy import USPPCIEPHY
        from litepcie.core import LitePCIeEndpoint, LitePCIeMSI, LitePCIeMSIMultiVector, LitePCIeMSIX
        from litepcie.frontend.dma import LitePCIeDMA
        from litepcie.frontend.wishbone import LitePCIeWishboneMaster

        # Checks.
        self.check_if_exists(name)
        if self.csr.data_width != 32:
            self.logger.error("PCIe requires {} == 32, got {}.".format(
                colorer("csr_data_width"), colorer(self.csr.data_width, color="red")))
            raise SoCError()

        # PCIe submodule naming (allows projects to keep legacy CSR names for DMA/MSI).
        if dma_name_prefix is None:
            dma_name_prefix = f"{name}_dma"
        if msi_name is None:
            msi_name = f"{name}_msi"

        # Endpoint.
        self.check_if_exists(f"{name}_endpoint")
        # Options passed only when used, to keep working with a LitePCIe that does not have them.
        endpoint_kwargs = {}
        if cmp_bufs_shared:
            endpoint_kwargs["cmp_bufs_shared"] = True # Completion buffers of all the tags in one memory.
        endpoint = LitePCIeEndpoint(phy,
            max_pending_requests = max_pending_requests,
            endianness           = phy.endianness,
            address_width        = address_width,
            cmp_bufs_buffered    = cmp_bufs_buffered,
            with_ptm             = with_ptm,
            **endpoint_kwargs,
        )
        self.add_module(name=f"{name}_endpoint", module=endpoint)

        # MMAP.
        self.check_if_exists(f"{name}_mmap")
        mmap = LitePCIeWishboneMaster(endpoint,
            base_address  = csr_origin,
            qword_aligned = getattr(phy, "qword_aligned", False),
        )
        self.add_module(name=f"{name}_mmap", module=mmap)
        self.bus.add_master(name=f"{name}_mmap", master=mmap.wishbone)

        # MSI.
        if with_msi:
            if msi_type not in ["msi", "msi-multi-vector", "msi-x"]:
                self.logger.error("PCIe {} {}: must be \"msi\", \"msi-multi-vector\" or \"msi-x\".".format(
                    colorer("msi_type"), colorer(msi_type, color="red")))
                raise SoCError()
            self.check_if_exists(msi_name)
            if msi_type == "msi":
                msi = LitePCIeMSI(width=msi_width)
            if msi_type == "msi-multi-vector":
                msi = LitePCIeMSIMultiVector(width=msi_width)
            if msi_type == "msi-x":
                msi = LitePCIeMSIX(endpoint=endpoint, width=msi_width)
                # The PCIe Hard IPs advertise the MSI-X Table at BAR0 0x2000 and the PBA at BAR0
                # 0x1808 (S7PCIEPHY MSIx_Table_Offset/MSIx_PBA_Offset, LFCPNXPCIEPHY LMMI fixups),
                # matching the LitePCIe standalone CSR map. BAR0 maps the CSR space: place the MSI-X
                # CSRs (PBA at +0x8) and Table at these offsets.
                msix_csrs = {
                    msi_name            : 0x1808 - 0x8,
                    f"{msi_name}_table" : 0x2000,
                }
                for csr_name, csr_offset in msix_csrs.items():
                    if csr_offset % self.csr.paging:
                        self.logger.error("PCIe MSI-X {} at 0x{:x} {} CSR paging 0x{:x}.".format(
                            colorer(csr_name),
                            csr_offset,
                            colorer("not aligned on", color="red"),
                            self.csr.paging))
                        raise SoCError()
                    csr_loc = csr_offset//self.csr.paging
                    for k, v in self.csr.locs.items():
                        if (v == csr_loc) and (k != csr_name):
                            self.logger.error("PCIe MSI-X {} requires CSR Location {} (0x{:x}), {} by {}.".format(
                                colorer(csr_name),
                                colorer(csr_loc),
                                csr_offset,
                                colorer("already used", color="red"),
                                colorer(k)))
                            raise SoCError()
                    if self.csr.locs.get(csr_name, None) != csr_loc:
                        self.csr.add(csr_name, csr_loc)
            self.add_module(name=msi_name, module=msi)
            if msi_type in ["msi", "msi-multi-vector"]:
                self.comb += msi.source.connect(phy.msi)
            self.msis = dict(msis or {})
        elif msis:
            self.logger.warning("PCIe {} {}: requires with_msi=True.".format(
                colorer("msis", color="yellow"),
                colorer("ignored", color="yellow")))

        # DMAs.
        def _pcie_dma_depth(name, depth, index, default=None):
            if depth is None:
                return default
            try:
                if isinstance(depth, dict):
                    return depth[index]
                if isinstance(depth, (list, tuple)):
                    return depth[index]
            except (IndexError, KeyError) as e:
                self.logger.error("PCIe {} missing entry for DMA {}.".format(
                    colorer(name, color="red"),
                    colorer(index)))
                raise SoCError() from e
            return depth

        for i in range(ndmas):
            if not with_msi:
                self.logger.error("PCIe {} requires {}.".format(
                    colorer("ndmas > 0"), colorer("with_msi=True", color="red")))
                raise SoCError()
            dma_name = f"{dma_name_prefix}{i}"
            self.check_if_exists(dma_name)
            dma_kwargs = {}
            if dma_table_buffered:
                dma_kwargs["table_buffered"] = True # Descriptor tables in Block RAM.
            dma = LitePCIeDMA(phy, endpoint,
                with_buffering         = with_dma_buffering,
                buffering_depth        = _pcie_dma_depth("dma_buffering_depths",        dma_buffering_depths,        i, dma_buffering_depth),
                writer_buffering_depth = _pcie_dma_depth("dma_writer_buffering_depths", dma_writer_buffering_depths, i, dma_writer_buffering_depth),
                reader_buffering_depth = _pcie_dma_depth("dma_reader_buffering_depths", dma_reader_buffering_depths, i, dma_reader_buffering_depth),
                with_loopback          = with_dma_loopback,
                with_synchronizer      = with_dma_synchronizer,
                with_monitor           = with_dma_monitor,
                with_status            = with_dma_status, status_width=status_width,
                with_table             = with_dma_table,
                address_width          = address_width,
                data_width             = data_width,
                **dma_kwargs,
            )
            self.add_module(name=dma_name, module=dma)
            if with_dma_table and map_dma_irqs:
                self.msis[f"{name.upper()}_DMA{i}_WRITER"] = dma.writer.irq
                self.msis[f"{name.upper()}_DMA{i}_READER"] = dma.reader.irq
        # Prefix the constants with the instance name so a second add_pcie() does not abort on
        # duplicate constants; keep the legacy unprefixed constants for the default instance.
        self.add_constant(f"{name}_DMA_CHANNELS",   ndmas)
        self.add_constant(f"{name}_DMA_ADDR_WIDTH", address_width)
        if name == "pcie":
            self.add_constant("DMA_CHANNELS",   ndmas)
            self.add_constant("DMA_ADDR_WIDTH", address_width)

        # Map/Connect MSI IRQs.
        if with_msi and auto_map_msi_irqs:
            if len(self.msis) > msi_width:
                self.logger.error("PCIe MSI mapping has {} IRQs but MSI width is {}.".format(
                    colorer(len(self.msis), color="red"), colorer(msi_width)))
                raise SoCError()
            for i, (k, v) in enumerate(sorted(self.msis.items())):
                self.comb += msi.irqs[i].eq(v)
                self.add_constant(k + "_INTERRUPT", i)

        # Timing constraints.
        self.platform.add_false_path_constraints(self.crg.cd_sys.clk, phy.cd_pcie.clk)

    # Add Video ColorBars Pattern ------------------------------------------------------------------
    def add_video_colorbars(self, name="video_colorbars", phy=None, timings="800x600@60Hz", clock_domain="sys"):
        if phy is None:
            self.logger.error("Video colorbars requires {}.".format(colorer("phy", color="red")))
            raise SoCError()

        # Imports.
        from litex.soc.cores.video import VideoTimingGenerator, ColorBarsPattern

        # Video Timing Generator.
        self.check_if_exists(f"{name}_vtg")
        vtg = VideoTimingGenerator(default_video_timings=timings if isinstance(timings, str) else timings[1])
        vtg = ClockDomainsRenamer(clock_domain)(vtg)
        self.add_module(name=f"{name}_vtg", module=vtg)

        # ColorsBars Pattern.
        self.check_if_exists(name)
        colorbars = ClockDomainsRenamer(clock_domain)(ColorBarsPattern())
        self.add_module(name=name, module=colorbars)

        # Connect Video Timing Generator to ColorsBars Pattern.
        self.comb += [
            vtg.source.connect(colorbars.vtg_sink),
            colorbars.source.connect(phy if isinstance(phy, stream.Endpoint) else phy.sink)
        ]

    # Add Video Terminal ---------------------------------------------------------------------------
    def add_video_terminal(self, name="video_terminal", phy=None, timings="800x600@60Hz", clock_domain="sys",
                           with_extended_csi=False, visible_cols=None):
        if phy is None:
            self.logger.error("Video terminal requires {}.".format(colorer("phy", color="red")))
            raise SoCError()
        if not hasattr(self, "uart"):
            self.logger.error("Video terminal requires {} peripheral.".format(
                colorer("uart", color="red")))
            raise SoCError()
        try:
            _, hres, vres = parse_video_timing_resolution(timings)
        except ValueError as e:
            self.logger.error(str(e))
            raise SoCError() from e

        # Imports.
        from litex.soc.cores.video import VideoTimingGenerator, VideoTerminal

        # Video Timing Generator.
        self.check_if_exists(f"{name}_vtg")
        vtg = VideoTimingGenerator(default_video_timings=timings if isinstance(timings, str) else timings[1])
        vtg = ClockDomainsRenamer(clock_domain)(vtg)
        self.add_module(name=f"{name}_vtg", module=vtg)

        # Video Terminal.
        vt = VideoTerminal(
            hres = hres,
            vres = vres,
            with_extended_csi = with_extended_csi,
            visible_cols      = visible_cols,
        )
        vt = ClockDomainsRenamer(clock_domain)(vt)
        self.add_module(name=name, module=vt)

        # Connect Video Timing Generator to Video Terminal.
        self.comb += vtg.source.connect(vt.vtg_sink)

        # Connect UART to Video Terminal.
        uart_cdc = stream.ClockDomainCrossing([("data", 8)], cd_from="sys", cd_to=clock_domain)
        self.add_module(name=f"{name}_uart_cdc", module=uart_cdc)
        self.comb += [
            uart_cdc.sink.valid.eq(self.uart.tx_fifo.source.valid & self.uart.tx_fifo.source.ready),
            uart_cdc.sink.data.eq(self.uart.tx_fifo.source.data),
            uart_cdc.source.connect(vt.uart_sink),
        ]

        # Connect Video Terminal to Video PHY.
        self.comb += vt.source.connect(phy if isinstance(phy, stream.Endpoint) else phy.sink)

    # Add Video Framebuffer ------------------------------------------------------------------------
    def _get_video_framebuffer_region(self, name, size, region_name="main_ram", base=None):
        memory = self.bus.regions.get(region_name, None)
        if memory is None:
            self.logger.error("Video framebuffer memory region {} {}.".format(
                colorer(region_name, color="red"), colorer("not found", color="red")))
            raise SoCError()
        if "r" not in memory.mode:
            self.logger.error("Video framebuffer memory region {} is not {}.".format(
                colorer(region_name, color="red"), colorer("readable", color="red")))
            raise SoCError()

        size_pow2 = 2**log2_int(size, False)
        if base is None:
            base = self.mem_map.get(name, None)
        if base is None:
            memory_end = memory.origin + memory.size
            base       = (memory_end - size_pow2) & ~(size_pow2 - 1)
        if (not isinstance(base, int)) or isinstance(base, bool):
            self.logger.error("Video framebuffer base must be an {}.".format(
                colorer("integer", color="red")))
            raise SoCError()
        if (base < memory.origin) or ((base + size_pow2) > (memory.origin + memory.size)):
            self.logger.error("{} of size {} does not fit in {}:".format(
                colorer(name, color="red"),
                colorer("0x{:08x}".format(size)),
                colorer(region_name)))
            self.logger.error(str(memory))
            raise SoCError()

        return SoCRegion(
            origin = base,
            size   = size,
            mode   = memory.mode,
            cached = memory.cached,
            linker = True,
        )

    def _get_video_framebuffer_dma_port(self, region_name="main_ram", dma_port=None):
        if dma_port is None and hasattr(self, "sdram") and region_name == "main_ram":
            return self.sdram.crossbar.get_port(mode="read"), None

        dma_bus = getattr(self, "dma_bus", self.bus)
        if dma_port is None:
            dma_port = wishbone.Interface(
                data_width = dma_bus.data_width,
                adr_width  = dma_bus.get_address_width(standard="wishbone", addressing="word"),
                addressing = "word",
                mode       = "r",
            )
        return dma_port, dma_bus if isinstance(dma_port, wishbone.Interface) else None

    def add_video_framebuffer(self, name="video_framebuffer", phy=None,
        timings="800x600@60Hz", clock_domain="sys", format="rgb888",
        fifo_depth=64*KILOBYTE, region_name="main_ram", base=None, dma_port=None,
        clock_faster_than_sys=None):
        """Add a memory-backed video framebuffer.

        ``region_name`` selects the readable memory region containing the
        framebuffer. Main RAM uses a native LiteDRAM read port when available;
        other regions use a read-only Wishbone master on the SoC DMA/system bus.
        ``dma_port`` can override the automatically selected port.

        ``clock_faster_than_sys`` selects where DMA words wider than a pixel are
        converted to pixels (VideoFrameBuffer): in the video clock domain after
        the clock domain crossing (True) or in sys before it (False, one pixel
        per sys cycle at most). None (default): in the video clock domain unless
        sys is at least 25% faster than the pixel clock (margin for the DMA and
        converter bubbles: ex, 720p60 at 74.25MHz with a 75MHz sys underflows
        when converting in sys).
        """
        if phy is None:
            self.logger.error("Video framebuffer requires {}.".format(colorer("phy", color="red")))
            raise SoCError()
        try:
            _, hres, vres = parse_video_timing_resolution(timings)
        except ValueError as e:
            self.logger.error(str(e))
            raise SoCError() from e

        # Imports.
        from litex.soc.cores.video import VideoTimingGenerator, VideoFrameBuffer
        from litex.soc.cores.video import video_framebuffer_size

        # Video Timing Generator / FrameBuffer Checks.
        self.check_if_exists(f"{name}_vtg")
        self.check_if_exists(name)
        if name in self.bus.regions or name in self.bus.io_regions:
            self.logger.error("{} already declared as video framebuffer Region.".format(
                colorer(name, color="red")))
            raise SoCError()
        try:
            framebuffer_size = video_framebuffer_size(hres, vres, format)
        except KeyError as e:
            self.logger.error("Unsupported video framebuffer format {}.".format(
                colorer(format, color="red")))
            raise SoCError() from e
        if (not isinstance(fifo_depth, int)) or isinstance(fifo_depth, bool) or (fifo_depth <= 0):
            self.logger.error("Video framebuffer FIFO depth must be a {}.".format(
                colorer("positive integer", color="red")))
            raise SoCError()
        framebuffer_region = self._get_video_framebuffer_region(
            name        = name,
            size        = framebuffer_size,
            region_name = region_name,
            base        = base,
        )
        dma_port, dma_bus = self._get_video_framebuffer_dma_port(
            region_name = region_name,
            dma_port    = dma_port,
        )
        if dma_bus is not None and f"{name}_dma" in dma_bus.masters:
            self.logger.error("{} already declared as video framebuffer DMA Bus Master.".format(
                colorer(f"{name}_dma", color="red")))
            raise SoCError()

        # Video Timing Generator.
        vtg = VideoTimingGenerator(default_video_timings=timings if isinstance(timings, str) else timings[1])
        vtg = ClockDomainsRenamer(clock_domain)(vtg)

        # Video FrameBuffer.
        if clock_faster_than_sys is None:
            clock_faster_than_sys = 1.25*vtg.video_timings["pix_clk"] > self.sys_clk_freq
        vfb = VideoFrameBuffer(dma_port,
            hres                  = hres,
            vres                  = vres,
            base                  = framebuffer_region.origin,
            fifo_depth            = fifo_depth,
            format                = format,
            clock_domain          = clock_domain,
            clock_faster_than_sys = clock_faster_than_sys,
        )
        bytes_per_word = dma_port.data_width//8
        if framebuffer_region.origin % bytes_per_word:
            self.logger.error("Video framebuffer base {} is not aligned to the DMA port's {}-byte data width.".format(
                colorer("0x{:08x}".format(framebuffer_region.origin), color="red"),
                colorer(bytes_per_word)))
            raise SoCError()

        # Bus / Modules.
        self.bus.add_region(name, framebuffer_region)
        if dma_bus is not None:
            dma_bus.add_master(name=f"{name}_dma", master=dma_port)
        self.add_module(name=f"{name}_vtg", module=vtg)
        self.add_module(name=name, module=vfb)

        # Connect Video Timing Generator to Video FrameBuffer.
        self.comb += vtg.source.connect(vfb.vtg_sink)

        # Connect Video FrameBuffer to Video PHY.
        self.comb += vfb.source.connect(phy if isinstance(phy, stream.Endpoint) else phy.sink)

        # Constants.
        self.add_constant("VIDEO_FRAMEBUFFER_BASE", framebuffer_region.origin)
        self.add_constant("VIDEO_FRAMEBUFFER_HRES", hres)
        self.add_constant("VIDEO_FRAMEBUFFER_VRES", vres)
        self.add_constant("VIDEO_FRAMEBUFFER_DEPTH", vfb.depth)

# SoCCore ------------------------------------------------------------------------------------------

class SoCCore(LiteXSoC):
    # Default register/interrupt/memory mappings (can be redefined by user).
    csr_map       = {}
    interrupt_map = {}
    mem_map       = {
        "rom"      : 0x00000000,
        "sram"     : 0x01000000,
        "main_ram" : 0x40000000,
    }

    def _get_mem_map_origin(self, name):
        origin = self.mem_map.get(name, None)
        if origin is None:
            self.logger.error("Memory region {} origin is not defined in mem_map.".format(
                colorer(name, color="red")))
            raise SoCError()
        return origin

    def __init__(self, platform, clk_freq,
        # Bus parameters.
        bus_standard               = "wishbone",
        bus_data_width             = 32,
        bus_address_width          = 32,
        bus_addressing             = None,
        bus_timeout                = int(1e6),
        bus_bursting               = False,
        bus_interconnect           = "shared",
        bus_arbiter                = "default",
        bus_low_latency            = False,

        # CPU parameters.
        cpu_type                   = "vexriscv",
        cpu_reset_address          = None,
        cpu_variant                = None,
        cpu_cfu                    = None,

        # CFU parameters.
        cfu_filename               = None,

        # ROM parameters.
        integrated_rom_size        = 0,
        integrated_rom_mode        = "rx",
        integrated_rom_init        = None,

        # SRAM parameters.
        integrated_sram_size       = 0x2000,
        integrated_sram_init       = None,

        # MAIN_RAM parameters.
        integrated_main_ram_size   = 0,
        integrated_main_ram_init   = None,

        # CSR parameters.
        csr_data_width             = 32,
        csr_address_width          = 14,
        csr_paging                 = 0x800,
        csr_ordering               = "big",

        # Interrupt parameters.
        irq_n_irqs                 = 32,

        # Identifier parameters.
        ident                      = "",
        ident_version              = False,

        # UART parameters.
        with_uart                  = True,
        uart_name                  = "serial",
        uart_baudrate              = 115200,
        uart_fifo_depth            = 16,
        uart_pads                  = None,
        uart_with_dynamic_baudrate = False,
        uart_rx_fifo_rx_we         = False,

        # Timer parameters.
        with_timer                 = True,
        timer_uptime               = False,

        # Controller parameters.
        with_ctrl                  = True,

        # JTAGBone.
        with_jtagbone              = False,
        jtagbone_chain             = 1,

        # CPU JTAG Debug.
        with_cpu_jtag_debug        = False,
        cpu_jtag_debug_chain       = 4,
        cpu_jtag_debug_clk_freq    = 10e6,
        cpu_jtag_debug_transport   = "user",

        # UARTBone.
        with_uartbone              = False,

        # Watchdog.
        with_watchdog              = False,
        watchdog_width             = 32,
        watchdog_reset_delay       = None,
        watchdog_initial_cycles    = 0,

        # Others.
        **kwargs):

        self.csr_map       = dict(self.csr_map)
        self.interrupt_map = dict(self.interrupt_map)
        self.mem_map       = dict(self.mem_map)

        # New LiteXSoC class -----------------------------------------------------------------------
        LiteXSoC.__init__(self, platform, clk_freq,
            bus_standard         = bus_standard,
            bus_data_width       = bus_data_width,
            bus_address_width    = bus_address_width,
            bus_addressing       = bus_addressing,
            bus_timeout          = bus_timeout,
            bus_bursting         = bus_bursting,
            bus_interconnect     = bus_interconnect,
            bus_arbiter          = bus_arbiter,
            bus_low_latency      = bus_low_latency,
            bus_reserved_regions = {},

            csr_data_width       = csr_data_width,
            csr_address_width    = csr_address_width,
            csr_paging           = csr_paging,
            csr_ordering         = csr_ordering,
            csr_reserved_csrs    = self.csr_map,

            irq_n_irqs           = irq_n_irqs,
            irq_reserved_irqs    = {},
        )

        # Warn on unknown arguments: they would otherwise be silently ignored (typos, unsupported
        # options). l2_size is deliberately tolerated: soc_core_argdict passes it through for the
        # targets to consume.
        for kwarg in kwargs:
            if kwarg in ["l2_size"]:
                continue
            self.logger.warning("SoCCore: unknown argument {} {}.".format(
                colorer(kwarg, color="yellow"),
                colorer("ignored", color="yellow")))

        # Parameters management --------------------------------------------------------------------

        # CPU.
        from litex.soc.cores import cpu

        cpu_type          = None if cpu_type          == "None" else cpu_type
        cpu_reset_address = None if cpu_reset_address == "None" else cpu_reset_address
        cpu_cls           = cpu.CPUS.get(cpu_type)

        self.cpu_type     = cpu_type
        self.cpu_variant  = cpu_variant
        if cpu_cfu is None:
            cpu_cfu = cfu_filename
        if integrated_rom_init is None:
            integrated_rom_init = []
        if integrated_sram_init is None:
            integrated_sram_init = []
        if integrated_main_ram_init is None:
            integrated_main_ram_init = []

        # ROM.
        # Initialize ROM from binary file when supported and provided.
        if cpu_cls is None or not cpu_cls.integrated_rom_supported:
            if integrated_rom_init != []:
                self.logger.warning("Integrated ROM initialization ignored: CPU does not support integrated ROM.")
            integrated_rom_size = 0
            integrated_rom_init = []
        elif isinstance(integrated_rom_init, str):
            integrated_rom_init = get_mem_data(integrated_rom_init,
                endianness = cpu_cls.endianness,
                data_width = bus_data_width
            )
            integrated_rom_init_size = len(integrated_rom_init)*(bus_data_width//8)
            integrated_rom_size      = max(integrated_rom_size, integrated_rom_init_size)
        self.integrated_rom_size        = integrated_rom_size
        self.integrated_rom_initialized = integrated_rom_init != []

        # SRAM.
        self.integrated_sram_size = integrated_sram_size

        # MAIN RAM.
        self.integrated_main_ram_size = integrated_main_ram_size

        # Modules instances ------------------------------------------------------------------------

        # Add SoCController.
        if with_ctrl:
            self.add_controller(name="ctrl")

        # Add CPU.
        self.add_cpu(name=cpu_type,
            variant       = "standard" if cpu_variant is None else cpu_variant,
            reset_address = cpu_reset_address,
            cfu           = cpu_cfu)

        # Add User's interrupts.
        if self.irq.enabled:
            for name, loc in self.interrupt_map.items():
                self.irq.add(name, loc)

        # Add integrated ROM.
        if integrated_rom_size:
            self.add_rom(name="rom",
                origin   = self.cpu.reset_address,
                size     = integrated_rom_size,
                contents = integrated_rom_init,
                mode     = integrated_rom_mode
            )

        # Add integrated SRAM.
        if integrated_sram_size:
            self.add_ram(name="sram",
                origin   = self._get_mem_map_origin("sram"),
                size     = integrated_sram_size,
                contents = integrated_sram_init,
            )

        # Add integrated MAIN_RAM (only useful when no external SRAM/SDRAM is available).
        if integrated_main_ram_size:
            self.add_ram(name="main_ram",
                origin   = self._get_mem_map_origin("main_ram"),
                size     = integrated_main_ram_size,
                contents = integrated_main_ram_init,
            )

        # Add Identifier.
        if ident != "":
            self.add_identifier(name="identifier",
                identifier      = ident,
                with_build_time = ident_version,
            )

        # Add UARTBone.
        if with_uartbone:
            if uart_name == "serial":
                self.logger.error("UARTBone cannot be used with default serial UART.")
                raise SoCError()
            self.add_uartbone(name="uartbone",
                baudrate              = uart_baudrate,
                with_dynamic_baudrate = uart_with_dynamic_baudrate,
            )

        # Add UART.
        if with_uart:
            self.add_uart(name="uart",
                uart_name             = uart_name,
                uart_pads             = uart_pads,
                baudrate              = uart_baudrate,
                fifo_depth            = uart_fifo_depth,
                with_dynamic_baudrate = uart_with_dynamic_baudrate,
                rx_fifo_rx_we         = uart_rx_fifo_rx_we,
            )

        # Add JTAGBone.
        if with_jtagbone:
            if uart_name == "jtag_uart":
                self.logger.error("JTAGBone cannot be used with JTAG UART.")
                raise SoCError()
            self.add_jtagbone(name="jtagbone", chain=jtagbone_chain)

        # Add CPU JTAG Debug.
        if with_cpu_jtag_debug:
            self.add_cpu_jtag_debug(
                chain     = cpu_jtag_debug_chain,
                clk_freq  = cpu_jtag_debug_clk_freq,
                transport = cpu_jtag_debug_transport,
            )

        # Add Timer.
        if with_timer:
            self.add_timer(name="timer0")
            if timer_uptime:
                self.timer0.add_uptime()

        # Add Watchdog.
        if with_watchdog:
            self.add_watchdog(name="watchdog0",
                width=watchdog_width, reset_delay=watchdog_reset_delay,
                initial_cycles=watchdog_initial_cycles)

    # Methods --------------------------------------------------------------------------------------

    # Aliases (for back-compat with code that read these as plain attributes) ----------------------

    @property
    def mem_regions(self):
        return self.bus.regions

    @property
    def clk_freq(self):
        return self.sys_clk_freq

    @property
    def csr_data_width(self):
        return self.csr.data_width

# SoCCore arguments --------------------------------------------------------------------------------

def soc_core_cpu_cfu_supported(cpu_cls, cpu_variant=None):
    if cpu_cls is None or not hasattr(cpu_cls, "add_cfu"):
        return False

    cpu_variant = "standard" if cpu_variant is None else cpu_variant
    return (cpu_variant in getattr(cpu_cls, "variants", [])) and ("cfu" in cpu_variant)


def soc_core_args(parser, cpu_type="vexriscv", cpu_variant=None):
    from litex.soc.cores import cpu

    cpu_cls = cpu.CPUS.get(cpu_type)
    integrated_rom_supported = (cpu_cls is None) or getattr(cpu_cls, "integrated_rom_supported", True)

    soc_group = parser.add_argument_group(title="SoC options")
    # Bus parameters.
    soc_group.add_argument("--bus-standard",      default="wishbone",                 choices=SoCBusHandler.supported_standard,      help="Select bus standard.")
    soc_group.add_argument("--bus-data-width",    default=32,          type=auto_int, choices=SoCBusHandler.supported_data_width,    help="Bus data-width.")
    soc_group.add_argument("--bus-address-width", default=32,          type=auto_int, choices=SoCBusHandler.supported_address_width, help="Bus address-width.")
    soc_group.add_argument("--bus-addressing",    default=None,                       choices=SoCBusHandler.supported_addressing,    help="Bus addressing (default: word for wishbone, byte for axi/axi-lite).")
    soc_group.add_argument("--bus-timeout",       default=int(1e6),    type=auto_int,                                                help="Bus timeout in cycles.")
    soc_group.add_argument("--bus-bursting",      action="store_true",                                                               help="Enable burst cycles on the bus if supported.")
    soc_group.add_argument("--bus-interconnect",  default="shared",                   choices=SoCBusHandler.supported_interconnect,  help="Select bus interconnect.")
    soc_group.add_argument("--bus-arbiter",       default="default",                  choices=SoCBusHandler.supported_arbiter,        help="Select bus arbiter.")
    soc_group.add_argument("--bus-low-latency",  action="store_true",                                                               help="Enable low-latency bus bridges when available.")

    # CPU parameters.
    soc_group.add_argument("--cpu-type",                 default="vexriscv",                 help="Select CPU: {}.".format(", ".join(map(str, cpu.CPUS.keys()))))
    if cpu_cls is not cpu.CPUNone:
        soc_group.add_argument("--cpu-variant",              default=None,                       help="CPU variant.")
        soc_group.add_argument("--cpu-reset-address",        default=None,       type=auto_int,  help="CPU reset address (Boot from Integrated ROM by default).")
        if soc_core_cpu_cfu_supported(cpu_cls, cpu_variant):
            soc_group.add_argument("--cpu-cfu",              default=None,                       help="Optional CPU CFU file/instance to add to the CPU.")

    # Controller parameters.
    soc_group.add_argument("--no-ctrl",                  action="store_true",                help="Disable controller.")

    # ROM parameters.
    if integrated_rom_supported:
        soc_group.add_argument("--integrated-rom-size",      default=0x20000,     type=auto_int, help="Size/enable the integrated (BIOS) ROM (automatically resized to BIOS size when smaller).")
        soc_group.add_argument("--integrated-rom-init",      default=None,        type=str,      help="Integrated ROM binary initialization file (override the BIOS when specified).")

    # SRAM parameters.
    soc_group.add_argument("--integrated-sram-size",     default=0x2000,      type=auto_int, help="Size/enable the integrated SRAM.")

    # MAIN_RAM parameters.
    soc_group.add_argument("--integrated-main-ram-size", default=None,        type=auto_int, help="Size/enable the integrated main RAM.")

    # CSR parameters.
    soc_group.add_argument("--csr-data-width",    default=32,    type=auto_int, choices=SoCCSRHandler.supported_data_width,    help="CSR bus data-width.")
    soc_group.add_argument("--csr-address-width", default=14,    type=auto_int, choices=SoCCSRHandler.supported_address_width, help="CSR bus address-width.")
    soc_group.add_argument("--csr-paging",        default=0x800, type=auto_int, choices=SoCCSRHandler.supported_paging,        help="CSR bus paging.")
    soc_group.add_argument("--csr-ordering",      default="big",                choices=SoCCSRHandler.supported_ordering,      help="CSR registers ordering.")

    # Identifier parameters.
    soc_group.add_argument("--ident",                    default=None,        type=str,      help="SoC identifier.")
    soc_group.add_argument("--no-ident-version",         action="store_true",                help="Disable date/time in SoC identifier.")

    # UART parameters.
    soc_group.add_argument("--no-uart",                  action="store_true",                help="Disable UART.")
    soc_group.add_argument("--uart-name",                default="serial",    type=str,      help="UART type/name.")
    soc_group.add_argument("--uart-baudrate",            default=115200,      type=auto_int, help="UART baudrate.")
    soc_group.add_argument("--uart-fifo-depth",          default=16,          type=auto_int, help="UART FIFO depth.")
    soc_group.add_argument("--uart-with-dynamic-baudrate", action="store_true",              help="Enable dynamic UART baudrate (tuning CSR).")
    soc_group.add_argument("--uart-rx-fifo-rx-we",       action="store_true",                help="Use FIFO RX We on UART RX path.")

    # UARTBone parameters.
    soc_group.add_argument("--with-uartbone",            action="store_true",                help="Enable UARTBone.")

    # JTAGBone parameters.
    soc_group.add_argument("--with-jtagbone",            action="store_true",                help="Enable JTAGBone support.")
    soc_group.add_argument("--jtagbone-chain",           default=1,          type=auto_int,  help="JTAGBone chain index.")

    # CPU JTAG Debug parameters.
    soc_group.add_argument("--with-cpu-jtag-debug",      action="store_true",                          help="Enable CPU JTAG debug access.")
    soc_group.add_argument("--cpu-jtag-debug-transport", default="user",      choices=["user", "csr"], help="CPU debug transport.")
    soc_group.add_argument("--cpu-jtag-debug-chain",     default=4,           type=auto_int,           help="CPU debug USER chain index (1-4).")
    soc_group.add_argument("--cpu-jtag-debug-clk-freq",  default=10e6,        type=float,              help="Maximum CPU debug USER TCK frequency for timing analysis (Hz).")

    # Timer parameters.
    soc_group.add_argument("--no-timer",                 action="store_true",                help="Disable timer.")
    soc_group.add_argument("--timer-uptime",             action="store_true",                help="Add an uptime capability to timer.")

    # Watchdog parameters.
    soc_group.add_argument("--with-watchdog",            action="store_true",                help="Enable Watchdog.")
    soc_group.add_argument("--watchdog-width",           default=32,   type=auto_int,        help="Watchdog width.")
    soc_group.add_argument("--watchdog-reset-delay",     default=None, type=auto_int,        help="Watchdog reset delay.")
    soc_group.add_argument("--watchdog-initial-cycles",  default=0,    type=auto_int,        help="Watchdog timeout after reset, in cycles, to cover the BIOS boot (0: watchdog disabled at reset).")

    # L2 Cache.
    soc_group.add_argument("--l2-size",                  default=8192, type=auto_int,        help="L2 cache size.")

def soc_core_argdict(args):
    r = dict()
    # Iterate on all arguments.
    soc_args  = inspect.getfullargspec(SoCCore.__init__).args
    full_args = soc_args + ["l2_size"]
    for a in full_args:
        # Exclude specific arguments.
        if a in ["self", "platform"]:
            continue
        # Handle specific with_xy case (--no_xy is exposed).
        if a in ["with_uart", "with_timer", "with_ctrl"]:
            arg = not getattr(args, a.replace("with", "no"), True)
        # Handle specific ident_version case (--no-ident-version is exposed).
        elif a in ["ident_version"]:
            arg = not getattr(args, "no_ident_version", True)
        # Regular cases.
        else:
            arg = getattr(args, a, None)
        # Fill Dict.
        if arg is not None:
            r[a] = arg
    return r

# SoCMini ------------------------------------------------------------------------------------------

class SoCMini(SoCCore):
    def __init__(self, *args, **kwargs):
        if "cpu_type" not in kwargs.keys():
            kwargs["cpu_type"] = "None"
        if "integrated_sram_size" not in kwargs.keys():
            kwargs["integrated_sram_size"] = 0
        if "with_uart" not in kwargs.keys():
            kwargs["with_uart"] = False
        if "with_timer" not in kwargs.keys():
            kwargs["with_timer"] = False

        SoCCore.__init__(self, *args, **kwargs)

# SoCMini arguments --------------------------------------------------------------------------------

soc_mini_args    = soc_core_args
soc_mini_argdict = soc_core_argdict
