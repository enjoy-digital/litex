#
# This file is part of LiteX.
#
# Copyright (c) 2020-2022 Florent Kermarrec <florent@enjoy-digital.fr>
# Copyright (c) 2020-2022 Dolu1990 <charles.papon.90@gmail.com>
# Copyright (c) 2026 Christian Klarhorst <cklarhor@techfak.uni-bielefeld.de>
# Copyright (c) 2026 Inochi Amaoto <inochiama@gmail.com>
# SPDX-License-Identifier: BSD-2-Clause

import os
import hashlib
import subprocess
from types import SimpleNamespace

from migen import *

from litex.gen import *

from litex import get_data_mod
from litex.soc.cores.cpu.naxriscv import NaxRiscv

from litex.soc.interconnect import axi
from litex.soc.interconnect.csr import *
from litex.soc.integration.soc import SoCRegion

from litex.soc.cores.cpu import CPU, CPU_GCC_TRIPLE_RISCV32, CPU_GCC_TRIPLE_RISCV64
from litex.soc.cores.ram.common import get_cpu_ram_filename

# Variants -----------------------------------------------------------------------------------------

CPU_VARIANTS = ["standard", "cached", "linux", "debian"]

# VexiiRiscv -----------------------------------------------------------------------------------------

class VexiiRiscv(CPU):
    category             = "softcore"
    family               = "riscv"
    name                 = "vexiiriscv"
    human_name           = "VexiiRiscv"
    variants             = CPU_VARIANTS
    endianness           = "little"
    nop                  = "nop"
    io_regions           = {0x8000_0000: 0x8000_0000} # Origin, Length.
    data_width           = None
    gcc_triple           = None
    linker_output_format = None

    netlist_name     = None
    # vexii params controlled by litex:
    litedram_width   = None
    with_supervisor  = False
    with_opensbi     = False
    vexii_args       = ""
    isa_map            = None
    internal_mem_map   = dict()
    # vexii params received from vexii:
    xlen               = None
    internal_bus_width = None
    pbus_address_width = 32
    pbus_data_width    = 32
    mbus_address_width = 32
    mbus_id_width      = 8
    dma_address_width  = 32
    dma_data_width     = None
    dma_id_width       = 4

    # ABI.
    @staticmethod
    def get_abi():
        abi = "lp64" if VexiiRiscv.xlen == 64 else "ilp32"
        if "d" in VexiiRiscv.isa_map:
            abi +="d"
        elif "f" in VexiiRiscv.isa_map:
            abi +="f"
        return abi


    # Arch.
    @staticmethod
    def get_arch(ignores = []):
        arch = f"rv{VexiiRiscv.xlen}i2p0_"

        # s/u is not accepted by the ISA string
        isas = "mafdcvh"

        for isa in isas:
            if isa in VexiiRiscv.isa_map:
                arch += isa

        extensions = list(filter(lambda v: len(v) > 1 and not v in ignores, VexiiRiscv.isa_map))
        if "m" in VexiiRiscv.isa_map and "zmmul" in extensions:
            extensions.remove("zmmul")
        if extensions:
            arch += "_" + "_".join(extensions)

        return arch

    # Arch for GCC march.
    def get_gcc_arch():
        # Keep BIOS/toolchain flags conservative. Vexii can expose privileged
        # or recent extensions that the default GCC might not support.
        arch = f"rv{VexiiRiscv.xlen}i2p0"
        isas = ""
        for isa in "mafdc":
            if isa in VexiiRiscv.isa_map:
                isas += isa

        if isas:
            arch += "_" + isas
        return arch

    # Memory Mapping.
    @property
    def mem_map(self):
        mapping = {
            "rom":      0x0000_0000,
            "sram":     0x1000_0000,
            "main_ram": 0x4000_0000,
            "csr":      0xf000_0000,
            "clint":    0xf001_0000,
        }

        if VexiiRiscv.soc_args.with_aplic:
            mapping["aplic_m"] = 0xf0c0_0000
            mapping["aplic_s"] = 0xf0e0_0000
        else:
            mapping["plic"] = 0xf0c0_0000

        if VexiiRiscv.soc_args.imsic_interrupt_number > 0:
            mapping["imsic_m"] = 0xf100_0000
            mapping["imsic_s"] = 0xf120_0000

        mapping.update(VexiiRiscv.internal_mem_map)
        return mapping

    # GCC Flags.
    @property
    def gcc_flags(self):
        flags =  f" -march={VexiiRiscv.get_gcc_arch()} -mabi={VexiiRiscv.get_abi()}"
        flags += f" -D__VexiiRiscv__"
        if "zicbom" in VexiiRiscv.isa_map:
            flags += f" -D__riscv_zicbom__"
        if VexiiRiscv.soc_args.with_aplic:
            flags += f" -D__riscv_aplic__"
        else:
            flags += f" -D__riscv_plic__"
        return flags

    # Reserved Interrupts.
    @property
    def reserved_interrupts(self):
        return {"noirq": 0}

    # Command line configuration arguments.
    @staticmethod
    def args_fill(parser):
        cpu_group = parser.add_argument_group(title="CPU options")
        VexiiRiscv.soc_keys = []
        VexiiRiscv.soc_arg_names = {}

        def add_soc_arg(*names, **kwargs):
            # SoCGen forwarding policy:
            # - add_soc_arg() registers options that will be forwarded to SocGen and will affect the netlist md5
            # - Forwarded flag names are derived from argparse 'dest' (underscores -> dashes)
            #   Use 'socgen_name=' to map a user-facing CLI option to a different SocGen flag name
            #   Use 'forward=False' to keep a LiteX-side option in soc_args without forwarding it
            # - store_true options are forwarded only if enabled
            # - scalar options (int/str) are forwarded unconditionally as --flag=value
            # - append options are forwarded once per entry: --flag <entry>
            forward     = kwargs.pop("forward", True)
            socgen_name = kwargs.pop("socgen_name", None)
            action = cpu_group.add_argument(*names, **kwargs)
            VexiiRiscv.soc_keys.append(action.dest)
            if forward:
                VexiiRiscv.soc_arg_names[action.dest] = socgen_name or action.dest.replace("_", "-")
            return action

        cpu_group.add_argument("--update-repo",      default="recommended", choices=["latest","wipe+latest","recommended","wipe+recommended","no"], help="Specify how the VexiiRiscv & SpinalHDL repo should be updated (latest: update to HEAD, recommended: Update to known compatible version, no: Don't update, wipe+*: Do clean&reset before checkout)")
        cpu_group.add_argument("--no-netlist-cache", action="store_true", help="Always (re-)build the netlist.")
        cpu_group.add_argument("--vexii-args",       default="",          help="Specify the CPU configuration")
        # Vexii: ISA
        cpu_group.add_argument("--with-isa",         action="extend",     dest="isa", nargs='+', default=[], help="Enabled ISA mapping")
        cpu_group.add_argument("--with-aia",         action="store_true", help="Enable AIA support (Use --with-isa instead).")

        # Vexii: topology / bus / clock / coherency
        add_soc_arg("--cpu-count", default=1, type=int,                          help="How many VexiiRiscv CPU.")
        add_soc_arg("--with-cpu-clk",                       action="store_true", help="The CPUs will use a decoupled clock")
        add_soc_arg("--with-axi3",                          action="store_true", help="mbus will be axi3 instead of axi4")
        add_soc_arg("--with-axilite-xlen",                  action="store_true", help="Use CPU XLEN as pBus AXI-Lite data width.")
        add_soc_arg("--with-coherent-dma", dest="with_dma", action="store_true", help="Enable coherent DMA accesses.")
        # Vexii: debug
        add_soc_arg("--with-jtag-tap",         action="store_true", help="Add a embedded JTAG tap for debugging.")
        add_soc_arg("--with-jtag-instruction", action="store_true", help="Add a JTAG instruction port which implement tunneling for debugging (TAP not included).")
        add_soc_arg("--with-swd-debug", dest="with_swd", socgen_name="with-swd", action="store_true", help="Use the SWD (SWCLK/SWDIO) debug transport instead of JTAG (RISC-V debug spec custom DTM).")
        # Vexii: cache
        add_soc_arg("--l2-bytes",      default=0, type=int, help="VexiiRiscv L2 bytes, 0 disables the feature.")
        add_soc_arg("--l2-ways",       default=4, type=int, help="VexiiRiscv L2 ways.")
        add_soc_arg("--l2-self-flush", default=None,        help="VexiiRiscv L2 ways will self flush on from,to,cycles")
        # Vexii: interrupts
        add_soc_arg("--with-aplic",                  action="store_true",   help="Enable APLIC.")
        add_soc_arg("--imsic-interrupts", dest="imsic_interrupt_number", socgen_name="imsic-interrupt-number", default=0, type=int, help="VexiiRiscv IMSIC interrupts, 0 disables this feature.")
        # Vexii: peripherals
        add_soc_arg("--vexii-video", dest="video",  action="append", default=[], help="Add the memory coherent video controller")
        add_soc_arg("--vexii-macsg", dest="mac_sg", action="append", default=[], help="Add the memory coherent ethernet mac")
        cpu_group.add_argument("--internal-device-mapping", dest="mem_map", action="append", nargs=2, default=[],
                                help="Set the memory mapping for internal peripheral device", metavar=("DEVICE", "ADDRESS")),
        cpu_group.add_argument("--io-region-mapping",       dest="io_map",  action="store",  nargs=2, default=None,
                                help="Set the io region mapping for peripheral device", metavar=("ADDRESS", "LENGTH")),

    @staticmethod
    def _reset_args():
        VexiiRiscv.with_supervisor    = False
        VexiiRiscv.with_opensbi       = False
        VexiiRiscv.vexii_args         = ""
        VexiiRiscv.isa_map            = None
        VexiiRiscv.pbus_address_width = 32
        VexiiRiscv.pbus_data_width    = 32
        VexiiRiscv.mbus_address_width = 32
        VexiiRiscv.mbus_id_width      = 8
        VexiiRiscv.dma_address_width  = 32
        VexiiRiscv.dma_data_width     = None
        VexiiRiscv.dma_id_width       = 4

    @staticmethod
    def _get_soc_args():
        soc_args = []
        for k, v in vars(VexiiRiscv.soc_args).items():
            name = VexiiRiscv.soc_arg_names.get(k)
            if name is None:
                continue
            if isinstance(v, bool):
                if v:
                    soc_args.append(f"--{name}")
            elif isinstance(v, (int, str)):
                soc_args.append(f"--{name}={v}")
            elif isinstance(v, list):
                for arg_value in v:
                    soc_args.append(f"--{name} {arg_value}")
            elif v is None:
                pass
            else:
                raise Exception(f"unimplemented: {type(v)}")
        return soc_args

    @staticmethod
    def _build_vexii_args(args, isa_map, with_user_isa=True):
        isa_map = set() if isa_map is None else set(isa_map)
        vexii_args = ""

        if with_user_isa:
            isa_map.update(args.isa)
        isa_map.update(["m", "zihpm", "zicntr"])
        vexii_args += " --with-mul --with-div --allow-bypass-from=0"
        vexii_args += " --fetch-l1 --fetch-l1-ways=2"
        vexii_args += " --lsu-l1 --lsu-l1-ways=2  --with-lsu-bypass"
        vexii_args += " --relaxed-branch"

        if args.cpu_variant in ["linux", "debian"]:
            VexiiRiscv.with_opensbi = True
            VexiiRiscv.with_supervisor = True
            isa_map.update(["a", "s", "u"])
            vexii_args += " --fetch-l1-ways=4 --fetch-l1-mem-data-width-min=64"
            vexii_args += " --lsu-l1-ways=4 --lsu-l1-mem-data-width-min=64"

        if args.cpu_variant in ["debian"]:
            isa_map.update(["c", "f", "d"])
            vexii_args += " --xlen=64 --fma-reduced-accuracy --fpu-ignore-subnormal"

        if args.cpu_variant in ["linux", "debian"]:
            vexii_args += " --with-btb --with-ras --with-gshare"

        if args.with_aia or args.imsic_interrupt_number > 0:
            isa_map.add("smaia")
            if "s" in isa_map:
                isa_map.add("ssaia")

        vexii_args += " --with-isa=" + ",".join(sorted(isa_map))
        VexiiRiscv.isa_map = isa_map
        return vexii_args

    @staticmethod
    def _source_dir():
        vdir = get_data_mod("cpu", "vexiiriscv").data_location
        ndir = os.path.join(vdir, "ext", "VexiiRiscv")
        return vdir, ndir

    @staticmethod
    def args_read(args):
        print(args)

        vdir, ndir = VexiiRiscv._source_dir()

        NaxRiscv.git_setup("VexiiRiscv", ndir, "https://github.com/SpinalHDL/VexiiRiscv.git", "dev", "0dc189e1335d7ad0739c3298de09fcb3d2b956d4", args.update_repo)

        if not args.cpu_variant:
            args.cpu_variant = "standard"

        VexiiRiscv._reset_args()

        if not args.io_map is None:
            VexiiRiscv.io_regions = {int(args.io_map[0], 0): int(args.io_map[1], 0)}
        VexiiRiscv.internal_mem_map.update({devinfo[0]: int(devinfo[1], 0) for devinfo in args.mem_map})

        VexiiRiscv.soc_args = SimpleNamespace(**{k:getattr(args,k) for k in VexiiRiscv.soc_keys})
        if VexiiRiscv.soc_args.with_swd and (VexiiRiscv.soc_args.with_jtag_tap or VexiiRiscv.soc_args.with_jtag_instruction):
            raise ValueError("--with-swd-debug and --with-jtag-tap/--with-jtag-instruction are mutually exclusive (one debug transport at a time).")
        VexiiRiscv.no_netlist_cache = args.no_netlist_cache
        VexiiRiscv.update_repo      = args.update_repo
        VexiiRiscv.vexii_args       = VexiiRiscv._build_vexii_args(args, VexiiRiscv.isa_map)
        VexiiRiscv.vexii_args      += " " + args.vexii_args
        metadata_args               = " ".join([VexiiRiscv.vexii_args] + VexiiRiscv._get_soc_args())

        md5_hash = hashlib.md5()
        md5_hash.update(b"interface-metadata-v1")
        md5_hash.update(metadata_args.encode("utf-8"))
        vexii_args_hash = md5_hash.hexdigest()
        ppath = os.path.join(vdir, str(vexii_args_hash) + ".py")
        if VexiiRiscv.no_netlist_cache or not os.path.exists(ppath):
            cmd = f"""cd {ndir} && sbt -batch "runMain vexiiriscv.soc.litex.PythonArgsGen {metadata_args} --python-file={str(ppath)}\""""
            subprocess.check_call(cmd, shell=True)
        # Loads variables like VexiiRiscv.isa_map, that set the RISC-V extensions.
        with open(ppath) as file:
            exec(file.read())

        # rebuild arguments
        VexiiRiscv.vexii_args  = VexiiRiscv._build_vexii_args(args, VexiiRiscv.isa_map, with_user_isa=False)
        VexiiRiscv.vexii_args += " " + args.vexii_args

        VexiiRiscv.gcc_triple = CPU_GCC_TRIPLE_RISCV32 if VexiiRiscv.xlen==32 else CPU_GCC_TRIPLE_RISCV64
        VexiiRiscv.linker_output_format = f"elf{VexiiRiscv.xlen}-littleriscv"


    def __init__(self, platform, variant):
        self.platform         = platform
        self.reset            = Signal()
        self.interrupt        = Signal(32)
        self.pbus             = pbus = axi.AXILiteInterface(
            address_width = VexiiRiscv.pbus_address_width,
            data_width    = VexiiRiscv.pbus_data_width,
        )

        self.periph_buses     = [pbus] # Peripheral buses (Connected to main SoC's bus).
        self.memory_buses     = []           # Memory buses (Connected directly to LiteDRAM).

        # # #

        self.tracer_valid = Signal()
        self.tracer_payload = Signal(8)

        # CPU Instance.
        self.cpu_params = dict(
            # Clk/Rst.
            i_litex_clk   = ClockSignal("sys"),
            i_litex_reset = ResetSignal("sys") | self.reset,

            o_debug=self.tracer_payload,

            # Patcher/Tracer.
            # o_patcher_tracer_valid   = self.tracer_valid,
            # o_patcher_tracer_payload = self.tracer_payload,

            # Interrupt.
            i_peripheral_externalInterrupts_port = self.interrupt,

            # Peripheral Memory Bus (AXI Lite Slave).
            o_pBus_awvalid = pbus.aw.valid,
            i_pBus_awready = pbus.aw.ready,
            o_pBus_awaddr  = pbus.aw.addr,
            o_pBus_awprot  = Open(),
            o_pBus_wvalid  = pbus.w.valid,
            i_pBus_wready  = pbus.w.ready,
            o_pBus_wdata   = pbus.w.data,
            o_pBus_wstrb   = pbus.w.strb,
            i_pBus_bvalid  = pbus.b.valid,
            o_pBus_bready  = pbus.b.ready,
            i_pBus_bresp   = pbus.b.resp,
            o_pBus_arvalid = pbus.ar.valid,
            i_pBus_arready = pbus.ar.ready,
            o_pBus_araddr  = pbus.ar.addr,
            o_pBus_arprot  = Open(),
            i_pBus_rvalid  = pbus.r.valid,
            o_pBus_rready  = pbus.r.ready,
            i_pBus_rdata   = pbus.r.data,
            i_pBus_rresp   = pbus.r.resp,
        )

        if VexiiRiscv.soc_args.with_cpu_clk:
            self.cpu_clk = Signal()
            self.cpu_params.update(
                i_cpu_clk = self.cpu_clk
            )

        if VexiiRiscv.soc_args.with_dma:
            dma_data_width = VexiiRiscv.dma_data_width or VexiiRiscv.internal_bus_width
            self.dma_bus = dma_bus = axi.AXIInterface(
                data_width    = dma_data_width,
                address_width = VexiiRiscv.dma_address_width,
                id_width      = VexiiRiscv.dma_id_width,
            )

            self.cpu_params.update(
                # DMA Bus.
                # --------
                # AW Channel.
                o_dma_bus_awready = dma_bus.aw.ready,
                i_dma_bus_awvalid = dma_bus.aw.valid,
                i_dma_bus_awid    = dma_bus.aw.id,
                i_dma_bus_awaddr  = dma_bus.aw.addr,
                i_dma_bus_awlen   = dma_bus.aw.len,
                i_dma_bus_awsize  = dma_bus.aw.size,
                i_dma_bus_awburst = dma_bus.aw.burst,
                i_dma_bus_awlock  = dma_bus.aw.lock,
                i_dma_bus_awcache = dma_bus.aw.cache,
                i_dma_bus_awprot  = dma_bus.aw.prot,
                i_dma_bus_awqos   = dma_bus.aw.qos,

                # W Channel.
                o_dma_bus_wready  = dma_bus.w.ready,
                i_dma_bus_wvalid  = dma_bus.w.valid,
                i_dma_bus_wdata   = dma_bus.w.data,
                i_dma_bus_wstrb   = dma_bus.w.strb,
                i_dma_bus_wlast   = dma_bus.w.last,

                # B Channel.
                i_dma_bus_bready  = dma_bus.b.ready,
                o_dma_bus_bvalid  = dma_bus.b.valid,
                o_dma_bus_bid     = dma_bus.b.id,
                o_dma_bus_bresp   = dma_bus.b.resp,

                # AR Channel.
                o_dma_bus_arready = dma_bus.ar.ready,
                i_dma_bus_arvalid = dma_bus.ar.valid,
                i_dma_bus_arid    = dma_bus.ar.id,
                i_dma_bus_araddr  = dma_bus.ar.addr,
                i_dma_bus_arlen   = dma_bus.ar.len,
                i_dma_bus_arsize  = dma_bus.ar.size,
                i_dma_bus_arburst = dma_bus.ar.burst,
                i_dma_bus_arlock  = dma_bus.ar.lock,
                i_dma_bus_arcache = dma_bus.ar.cache,
                i_dma_bus_arprot  = dma_bus.ar.prot,
                i_dma_bus_arqos   = dma_bus.ar.qos,

                # R Channel.
                i_dma_bus_rready  = dma_bus.r.ready,
                o_dma_bus_rvalid  = dma_bus.r.valid,
                o_dma_bus_rid     = dma_bus.r.id,
                o_dma_bus_rdata   = dma_bus.r.data,
                o_dma_bus_rresp   = dma_bus.r.resp,
                o_dma_bus_rlast   = dma_bus.r.last,
            )

        def add_io(direction, prefix, name, width, socgen_name=None):
            # direction: "i" or "o"
            # prefix: instance name (e.g. "mac0", "video0")
            # name: python/signal suffix (e.g. "tx_d", "hsync", "color_en")
            # socgen_name: optional override for the CPU param name (e.g. "hSync", "colorEn")
            composed = f"{prefix}_{name}"
            sig = Signal(width, name=composed)
            setattr(self, composed, sig)
            if socgen_name is None:
                socgen_name = name
            self.cpu_params[f"{direction}_{prefix}_{socgen_name}"] = sig
            return sig

        for video in VexiiRiscv.soc_args.video:
            args = {}
            for i, val in enumerate(video.split(",")):
                name, value = val.split("=")
                args.update({name: value})
            name = args["name"]
            add_io("o", name, "clk",      1, socgen_name="clk")
            add_io("o", name, "hsync",    1, socgen_name="hSync")
            add_io("o", name, "vsync",    1, socgen_name="vSync")
            add_io("o", name, "color_en", 1, socgen_name="colorEn")
            add_io("o", name, "color",   16, socgen_name="color")

        for macsg in VexiiRiscv.soc_args.mac_sg:
            args = {}
            for i, val in enumerate(macsg.split(",")):
                name, value = val.split("=")
                args.update({name: value})
            name = args["name"]
            add_io("i", name, "tx_ref_clk", 1)
            add_io("o", name, "tx_ctl", 2)
            add_io("o", name, "tx_d", 8)
            add_io("o", name, "tx_clk", 2)

            add_io("i", name, "rx_ctl", 2)
            add_io("i", name, "rx_d", 8)
            add_io("i", name, "rx_clk", 1)

    def set_reset_address(self, reset_address):
        VexiiRiscv.reset_address = reset_address
        VexiiRiscv.vexii_args += f" --reset-vector {reset_address}"

    # Cluster Name Generation.
    @staticmethod
    def generate_netlist_name():
        md5_hash = hashlib.md5()
        for k,v in vars(VexiiRiscv.soc_args).items():
            md5_hash.update(str(v).encode('utf-8'))
        md5_hash.update(str(VexiiRiscv.reset_address).encode('utf-8'))
        md5_hash.update(str(VexiiRiscv.litedram_width).encode('utf-8'))
        md5_hash.update(str(VexiiRiscv.xlen).encode('utf-8'))
        md5_hash.update(str(VexiiRiscv.memory_regions).encode('utf-8'))
        md5_hash.update(str(VexiiRiscv.vexii_args).encode('utf-8'))
        md5_hash.update(str(VexiiRiscv.with_opensbi).encode('utf-8'))
        md5_hash.update(str(VexiiRiscv.with_supervisor).encode('utf-8'))

        # md5_hash.update(str(VexiiRiscv.internal_bus_width).encode('utf-8'))


        digest = md5_hash.hexdigest()
        VexiiRiscv.netlist_name = "VexiiRiscvLitex_" + digest

    # Netlist Generation.
    @staticmethod
    def generate_netlist():
        vdir, ndir = VexiiRiscv._source_dir()
        sdir = os.path.join(vdir, "ext", "SpinalHDL")

        gen_args = []
        gen_args.append(f"--netlist-name={VexiiRiscv.netlist_name}")
        gen_args.append(f"--netlist-directory={vdir}")
        gen_args.append(VexiiRiscv.vexii_args)
        if VexiiRiscv.litedram_width:
            gen_args.append(f"--litedram-width={VexiiRiscv.litedram_width}")
        # gen_args.append(f"--internal_bus_width={VexiiRiscv.internal_bus_width}")
        for region in VexiiRiscv.memory_regions:
            gen_args.append(f"--memory-region={region[0]},{region[1]},{region[2]},{region[3]}")
        for device, address in VexiiRiscv.internal_mem_map.items():
            gen_args.append(" --device-region:{}={}".format(device, address))
        gen_args += VexiiRiscv._get_soc_args()

        cmd = f"""cd {ndir} && sbt -batch "runMain vexiiriscv.soc.litex.SocGen {" ".join(gen_args)}\""""
        print("VexiiRiscv generation command :")
        print(cmd)
        subprocess.check_call(cmd, shell=True)


    def add_sources(self, platform):
        vdir = get_data_mod("cpu", "vexiiriscv").data_location
        print(f"VexiiRiscv netlist : {self.netlist_name}")

        if VexiiRiscv.no_netlist_cache or not os.path.exists(os.path.join(vdir, self.netlist_name + ".v")):
            self.generate_netlist()

        # Add RAM.
        ram_filename    = get_cpu_ram_filename(platform, "1w_1rs")
        lutram_filename = get_cpu_ram_filename(platform, "1w_1ra")
        platform.add_source(os.path.join(vdir, ram_filename), "verilog")
        platform.add_source(os.path.join(vdir, lutram_filename), "verilog")

        # Add Cluster.
        platform.add_source(os.path.join(vdir,  self.netlist_name + ".v"), "verilog")

    def _add_instance_port(self, param_key, attr_name, width=1):
        sig = Signal(width, name=attr_name)
        setattr(self, attr_name, sig)
        self.cpu_params[param_key] = sig
        return sig

    def add_soc_components(self, soc):
        # Set Human-name.
        self.human_name = f"{self.human_name} ({VexiiRiscv.get_arch()})"

        if VexiiRiscv.with_opensbi:
            # Set UART/Timer0 CSRs to the ones used by OpenSBI.
            soc.csr.add("uart",   n=2)
            soc.csr.add("timer0", n=3)

            # Add OpenSBI region.
            soc.bus.add_region("opensbi", SoCRegion(origin=self.mem_map["main_ram"] + 0x00f0_0000, size=0x8_0000, cached=True, linker=True))

        # Define ISA.
        soc.add_config("CPU_COUNT", VexiiRiscv.soc_args.cpu_count)
        soc.add_config("CPU_ISA", VexiiRiscv.get_arch())
        soc.add_config("CPU_MMU", {32 : "sv32", 64 : "sv39"}[VexiiRiscv.xlen])

        if VexiiRiscv.soc_args.with_aplic:
            soc.bus.add_region("aplic_m",  SoCRegion(origin=soc.mem_map.get("aplic_m"),  size=0x20_0000, cached=False,  linker=True))
            soc.bus.add_region("aplic_s",  SoCRegion(origin=soc.mem_map.get("aplic_s"),  size=0x20_0000, cached=False,  linker=True))
        else:
            soc.bus.add_region("plic",  SoCRegion(origin=soc.mem_map.get("plic"),  size=0x40_0000, cached=False,  linker=True))

        if VexiiRiscv.soc_args.imsic_interrupt_number > 0:
            soc.bus.add_region("imsic_m",  SoCRegion(origin=soc.mem_map.get("imsic_m"),  size=0x20_0000, cached=False,  linker=True))
            soc.bus.add_region("imsic_s",  SoCRegion(origin=soc.mem_map.get("imsic_s"),  size=0x20_0000, cached=False,  linker=True))

        soc.bus.add_region("clint", SoCRegion(origin=soc.mem_map.get("clint"), size= 0x1_0000, cached=False,  linker=True))

        if VexiiRiscv.soc_args.with_jtag_tap:
            self._add_instance_port("i_debug_tap_jtag_tms", "jtag_tms")
            self._add_instance_port("i_debug_tap_jtag_tck", "jtag_clk")
            self._add_instance_port("i_debug_tap_jtag_tdi", "jtag_tdi")
            self._add_instance_port("o_debug_tap_jtag_tdo", "jtag_tdo")

        if VexiiRiscv.soc_args.with_jtag_instruction:
            self._add_instance_port("i_debug_tck",                             "jtag_clk")
            self._add_instance_port("i_debug_instruction_instruction_enable",  "jtag_enable")
            self._add_instance_port("i_debug_instruction_instruction_capture", "jtag_capture")
            self._add_instance_port("i_debug_instruction_instruction_shift",   "jtag_shift")
            self._add_instance_port("i_debug_instruction_instruction_update",  "jtag_update")
            self._add_instance_port("i_debug_instruction_instruction_reset",   "jtag_reset")
            self._add_instance_port("i_debug_instruction_instruction_tdi",     "jtag_tdi")
            self._add_instance_port("o_debug_instruction_instruction_tdo",     "jtag_tdo")

        if VexiiRiscv.soc_args.with_swd:
            # Three-wire SWDIO: the IOBUF/tristate belongs to the platform, not the black box.
            self._add_instance_port("i_debug_swd_swd_swclk",             "swd_clk")
            self._add_instance_port("i_debug_swd_swd_swdio_read",        "swdio_i")
            self._add_instance_port("o_debug_swd_swd_swdio_write",       "swdio_o")
            self._add_instance_port("o_debug_swd_swd_swdio_writeEnable", "swdio_oe")

        if VexiiRiscv.soc_args.with_jtag_instruction or VexiiRiscv.soc_args.with_jtag_tap or VexiiRiscv.soc_args.with_swd:
            # Create PoR Clk Domain for debug_reset.
            self.cd_debug_por = ClockDomain()
            self.comb += self.cd_debug_por.clk.eq(ClockSignal("sys"))

            # Create PoR debug_reset.
            debug_reset = Signal(reset=1)
            self.sync.debug_por += debug_reset.eq(0)

            # Debug resets.
            debug_ndmreset      = Signal()
            debug_ndmreset_last = Signal()
            debug_ndmreset_rise = Signal()
            self.cpu_params.update(
                i_debugReset        = debug_reset,
                o_debug_dm_ndmreset = debug_ndmreset,
            )

            # Request SoC Reset when debug_ndmreset rising edge.
            self.sync.debug_por += debug_ndmreset_last.eq(debug_ndmreset)
            self.comb += debug_ndmreset_rise.eq(debug_ndmreset & ~debug_ndmreset_last)
            soc.add_soc_reset_request(
                name       = "debug_ndmreset",
                reset      = debug_ndmreset_rise,
                hold_reset = debug_ndmreset,
            )

        self.soc_bus = soc.bus # FIXME: Save SoC Bus instance to retrieve the final mem layout on finalization.

    def add_memory_buses(self, address_width, data_width):
        VexiiRiscv.litedram_width = data_width

        mbus = axi.AXIInterface(
            data_width    = VexiiRiscv.litedram_width,
            address_width = VexiiRiscv.mbus_address_width,
            id_width      = VexiiRiscv.mbus_id_width,
            version       = "axi3" if VexiiRiscv.soc_args.with_axi3 else "axi4"
        )
        self.mBus_awallStrb = Signal()
        self.memory_buses.append(mbus)

        self.comb += mbus.aw.cache.eq(0xF)
        self.comb += mbus.aw.lock.eq(0)
        self.comb += mbus.aw.prot.eq(1)
        self.comb += mbus.aw.qos.eq(0)
        #self.comb += mbus.aw.region.eq(0)

        self.comb += mbus.ar.cache.eq(0xF)
        self.comb += mbus.ar.lock.eq(0)
        self.comb += mbus.ar.prot.eq(1)
        self.comb += mbus.ar.qos.eq(0)
        #self.comb += mbus.ar.region.eq(0)

        self.cpu_params.update(
            # Memory Bus (Master).
            # --------------------
            # AW Channel.
            o_mBus_awvalid   = mbus.aw.valid,
            i_mBus_awready   = mbus.aw.ready,
            o_mBus_awaddr    = mbus.aw.addr,
            o_mBus_awid      = mbus.aw.id,
            o_mBus_awlen     = mbus.aw.len,
            o_mBus_awsize    = mbus.aw.size,
            o_mBus_awburst   = mbus.aw.burst,
            o_mBus_awallStrb = self.mBus_awallStrb,
            # W Channel.
            o_mBus_wvalid    = mbus.w.valid,
            i_mBus_wready    = mbus.w.ready,
            o_mBus_wdata     = mbus.w.data,
            o_mBus_wstrb     = mbus.w.strb,
            o_mBus_wlast     = mbus.w.last,
            # B Channel.
            i_mBus_bvalid    = mbus.b.valid,
            o_mBus_bready    = mbus.b.ready,
            i_mBus_bid       = mbus.b.id,
            i_mBus_bresp     = mbus.b.resp,
            # AR Channel.
            o_mBus_arvalid   = mbus.ar.valid,
            i_mBus_arready   = mbus.ar.ready,
            o_mBus_araddr    = mbus.ar.addr,
            o_mBus_arid      = mbus.ar.id,
            o_mBus_arlen     = mbus.ar.len,
            o_mBus_arsize    = mbus.ar.size,
            o_mBus_arburst   = mbus.ar.burst,
            # R Channel.
            i_mBus_rvalid    = mbus.r.valid,
            o_mBus_rready    = mbus.r.ready,
            i_mBus_rdata     = mbus.r.data,
            i_mBus_rid       = mbus.r.id,
            i_mBus_rresp     = mbus.r.resp,
            i_mBus_rlast     = mbus.r.last,
        )

        if VexiiRiscv.soc_args.with_axi3:
            self.cpu_params.update(
                o_mBus_wid=mbus.w.id
            )

    def add_jtag(self, pads):
        self.comb += [
            self.jtag_tms.eq(pads.tms),
            self.jtag_clk.eq(pads.tck),
            self.jtag_tdi.eq(pads.tdi),
            pads.tdo.eq(self.jtag_tdo),
        ]

    def add_swd(self, pads):
        # pads carry the three-wire form (swclk, swdio_i, swdio_o, swdio_oe); a real board
        # collapses swdio_* into one bidirectional pin via an IOBUF at platform level.
        self.comb += [
            self.swd_clk.eq(pads.swclk),
            self.swdio_i.eq(pads.swdio_i),
            pads.swdio_o.eq(self.swdio_o),
            pads.swdio_oe.eq(self.swdio_oe),
        ]

    def do_finalize(self):
        assert hasattr(self, "reset_address")

        # Generate memory map from CPU perspective
        # vexiiriscv modes:
        # r,w,x,c  : readable, writeable, executable, caching allowed
        # io       : IO region (Implies P bus, preserve memory order, no dcache)
        # vexiiriscv bus:
        # p        : peripheral
        # m        : memory
        VexiiRiscv.memory_regions = []
        # for name, region in self.soc_bus.io_regions.items():
        #     VexiiRiscv.memory_regions.append( (region.origin, region.size, "io", "p") ) # IO is only allowed on the p bus
        for name, region in self.soc_bus.regions.items():
            if region.linker: # Remove virtual regions.
                continue
            if len(self.memory_buses) and name == 'main_ram': # m bus
                bus = "m"
            else:
                bus = "p"
            mode = region.mode
            mode += "c" if region.cached else ""
            VexiiRiscv.memory_regions.append( (region.origin, region.size, mode, bus) )

        from litex.build.efinix import EfinixPlatform
        if isinstance(self.platform, EfinixPlatform):
            VexiiRiscv.vexii_args = "--mmu-sync-read " + VexiiRiscv.vexii_args

        self.generate_netlist_name()

        # Do verilog instance.
        self.specials += Instance(self.netlist_name, **self.cpu_params)

        # Add verilog sources.
        self.add_sources(self.platform)
