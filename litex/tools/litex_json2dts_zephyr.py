#!/usr/bin/env python3

# Copyright (c) 2019-2021 Antmicro <www.antmicro.com>
# Copyright (c) 2021 Henk Vergonet <henk.vergonet@gmail.com>
#
# Zephyr DTS & config overlay generator for LiteX SoC.
#
# This script parses LiteX 'csr.json' file and generates DTS and config
# files overlay for Zephyr.

# Changelog:
# - 2021-07-05 Henk Vergonet <henk.vergonet@gmail.com>
#    removed dependency on intermediate interpretation layers
#    switch to JSON csr
#    fix uart size parameter
# - 2021-07-15 Henk Vergonet <henk.vergonet@gmail.com>
#    added identifier_mem handler as dna0
#    added spiflash as spi0
#

import argparse
import json

from litex.tools.litex_json2dts_common import get_riscv_cpu_isa_base, get_riscv_cpu_isa_extensions


def get_registers_of(name, csr):
    registers = csr['csr_registers']
    prefix    = name + "_"
    aliases   = [
        alias + "_" for alias in csr.get('csr_bases', {})
        if alias != name and alias.startswith(prefix)
    ]

    return [
        {
            **params,
            # describe size in bytes, not number of subregisters
            'size': params['size'] * 4,
            'name': r[len(name) + 1:],
        }
        for r, params in registers.items()
        if r.startswith(prefix) and not any(r.startswith(alias) for alias in aliases)
    ]


# Indentation helpers
INDENT_STR = '    '


def indent(line, levels=1):
    return INDENT_STR * levels + line


def indent_all(text, levels=1):
    return '\n'.join([indent(line, levels) for line in text.splitlines()])


def indent_all_but_first(text, levels=1):
    lines = text.splitlines()
    indented = indent_all('\n'.join(lines[1:]), levels)
    if indented:
        return lines[0] + '\n' + indented
    else:
        return lines[0]


# DTS formatting
def dts_open(name, parm):
    return "&{} {{\n".format(parm.get('alias', name))


def dts_close():
    return "};\n"


def dts_compatible(compatible, levels=1):
    if isinstance(compatible, str):
        compatible = [compatible]
    values = ", ".join(f'"{c}"' for c in compatible)
    return indent(f"compatible = {values};\n", levels)


def dts_status(levels=1):
    return indent('status = "okay";\n', levels)


def dts_interrupt_parent(name, csr, levels=1):
    if name + '_interrupt' in csr['constants']:
        return indent("interrupt-parent = <&intc0>;\n", levels)
    return ""


def dts_intr(name, csr, levels=1):
    irq = csr['constants'].get(name + '_interrupt', None)
    return indent(f"interrupts = <{irq} 1>;\n" if irq is not None else "", levels)


def dts_reg(regs, levels=1):
    dtsi = 'reg = <'

    formatted_registers = '>,\n<'.join(
        '0x{:x} 0x{:x}'.format(reg['addr'], reg['size'])
        for reg in regs
    )

    dtsi += indent_all_but_first(formatted_registers, 1)
    dtsi += '>;'

    return indent_all(dtsi, levels) + '\n'


def dts_reg_names(regs, levels=1):
    dtsi = 'reg-names = '

    formatted_registers = ',\n'.join(
        '"{}"'.format(reg['name'])
        for reg in regs
    )

    dtsi += indent_all_but_first(formatted_registers, 1)
    dtsi += ';'

    return indent_all(dtsi, levels) + '\n'

def dts_dma_coherent(csr, levels=1):
    if 'config_cpu_has_dma_bus' in csr['constants']:
        return indent('dma-coherent;\n', levels)
    return ''


# DTS handlers
def disabled_handler(name, parm, csr):
    return indent('status = "disabled";\n')

def cpu_handler(name, parm, csr):
    sys_freq = csr['constants']['config_clock_frequency']
    freq = sys_freq
    if 'config_cpu_system_clock_node_ref' in csr['constants']:
        freq = csr['constants'].get('config_cpu_clk_freq', freq)

    dtsi = indent("clock-frequency = <{}>;\n".format(freq))
    timebase = csr['constants'].get('config_cpu_timebase_frequency', sys_freq)
    dtsi += indent("timebase-frequency = <{}>;\n".format(timebase))

    cpu_isa = csr['constants'].get('config_cpu_isa')
    if csr['constants'].get('config_cpu_family') == 'riscv' and cpu_isa is not None:
        cpu_name = csr['constants'].get('config_cpu_name')
        dtsi += indent('riscv,isa-base = "{}";\n'.format(get_riscv_cpu_isa_base(cpu_isa)))
        dtsi += indent("riscv,isa-extensions = {};\n".format(
            get_riscv_cpu_isa_extensions(cpu_isa, cpu_name)))
    return dtsi

def ram_handler(name, parm, csr):
    mem_reg = {
        'addr': csr['memories'][name]['base'],
        'size': csr['memories'][name]['size'],
    }

    return dts_reg([mem_reg])


def ethmac_handler(name, parm, csr):
    rx_registers = get_registers_of(name + '_sram_writer', csr)
    for reg in rx_registers:
        reg['name'] = 'rx_' + reg['name']

    tx_registers = get_registers_of(name + '_sram_reader', csr)
    for reg in tx_registers:
        reg['name'] = 'tx_' + reg['name']

    eth_buffers = [{
        'name': 'rx_buffers',
        'addr': csr['memories'][name + '_rx']['base'],
        'size': csr['memories'][name + '_rx']['size'],
        'type': csr['memories'][name + '_rx']['type'],
    },
    {
        'name': 'tx_buffers',
        'addr': csr['memories'][name + '_tx']['base'],
        'size': csr['memories'][name + '_tx']['size'],
        'type': csr['memories'][name + '_tx']['type'],
    }]
    registers = rx_registers + tx_registers + eth_buffers

    dtsi = dts_reg(registers)
    dtsi += dts_reg_names(registers)
    dtsi += dts_intr(name, csr)
    # PTP Hardware Clock the frames are timestamped with (add_ethernet(with_ptp=True)).
    ptp_name = name.replace('mac', 'ptp')
    if ptp_name != name and len(get_registers_of(ptp_name, csr)) != 0:
        dtsi += indent('ptp-clock = <&{}>;\n'.format(_overlay_handlers[ptp_name]['alias']))
    return dtsi

def ethptp_handler(name, parm, csr):
    dtsi = peripheral_handler(name, parm, csr)
    # The clock is not in every SoC, so the node Zephyr has for it is disabled.
    dtsi += indent('status = "okay";\n')
    return dtsi

def ethphy_mdio_handler(name, parm, csr):
    registers = get_registers_of(name + '_mdio', csr)
    if len(registers) == 0:
        raise KeyError

    for reg in registers:
        reg["name"] = "mdio_" + reg["name"]

    dtsi = dts_reg(registers)
    dtsi += dts_reg_names(registers)
    return dtsi

def i2c_handler(name, parm, csr):
    registers = get_registers_of(name, csr)
    if len(registers) == 0:
        raise KeyError

    for reg in registers:
        if reg["name"] == "w":
            reg["name"] = "write"
        elif reg["name"] == "r":
            reg["name"] = "read"

    dtsi = dts_reg(registers)
    dtsi += dts_reg_names(registers)

    return dtsi


def i2s_handler(name, parm, csr):
    registers = get_registers_of(name, csr)
    if len(registers) == 0:
        raise KeyError

    fifo = {
        'name': 'fifo',
        'addr': csr['memories'][name]['base'],
        'size': csr['memories'][name]['size'],
        'type': csr['memories'][name]['type'],
    }
    registers.append(fifo)

    dtsi = dts_reg(registers)
    dtsi += dts_reg_names(registers)

    try:
        dtsi += dts_intr(name, csr)
    except KeyError as e:
        print('  dtsi key', e, 'not found, no interrupt override')
    return dtsi


def spimaster_handler(name, parm, csr):
    registers = get_registers_of(name, csr)
    if len(registers) == 0:
        raise KeyError

    dtsi = dts_reg(registers)
    dtsi += dts_reg_names(registers)

    dtsi += indent("clock-frequency = <{}>;\n".format(
        csr['constants'][name + '_frequency']))

    dtsi += indent("data-width = <{}>;\n".format(
        csr['constants'][name + '_data_width']))

    dtsi += indent("max-cs = <{}>;\n".format(
        csr['constants'][name + '_max_cs']))

    return dtsi


def spiflash_handler(name, parm, csr):
    registers = get_registers_of(name, csr)
    if len(registers) == 0:
        raise KeyError

    # Add memory mapped region for spiflash, the linker script in zephyr expects this region to be
    # the entry with the name flash_mmap in the reg property of the spi controller.
    try:
        registers.append({
            'addr': csr['memories'][name]['base'],
            'size': csr['memories'][name]['size'],
            'name': 'flash_mmap',
        })
    except KeyError as e:
        print('memory mapped', e, 'not found')

    dtsi = dts_reg(registers)
    dtsi += dts_reg_names(registers)

    dtsi += indent("clock-frequency = <{}>;\n".format(
        csr['constants'][name + '_phy_frequency']))

    try:
        dtsi += dts_intr(name, csr)
    except KeyError as e:
        print('  dtsi key', e, 'not found, no interrupt override')

    return dtsi

def uart_handler(name, parm, csr):
    registers = get_registers_of(name, csr)
    if len(registers) == 0:
        raise KeyError

    dtsi = dts_reg(registers)
    dtsi += dts_reg_names(registers)

    if csr['constants'].get('config_' + name + '_rx_fifo_rx_we', False):
        dtsi += indent("rx-fifo-rx-we;\n")

    try:
        dtsi += dts_intr(name, csr)
    except KeyError as e:
        print('  dtsi key', e, 'not found, no interrupt override')
    return dtsi

def peripheral_handler(name, parm, csr):
    registers = get_registers_of(name, csr)
    if len(registers) == 0:
        raise KeyError

    dtsi = dts_reg(registers)
    dtsi += dts_reg_names(registers)

    try:
        dtsi += dts_intr(name, csr)
    except KeyError as e:
        print('  dtsi key', e, 'not found, no interrupt override')

    dtsi += dts_dma_coherent(csr)
    return dtsi


_overlay_handlers = {
    'cpu': {
        'handler': cpu_handler,
        'alias': '{/cpus}',
    },
    'ctrl': {
        'handler': peripheral_handler,
        'alias': 'ctrl0',
        'compatible': 'litex,soc-controller',
        'node': 'soc_controller',
    },
    'uart': {
        'handler': uart_handler,
        'alias': 'uart0',
        'compatible': 'litex,uart',
        'node': 'serial',
        'soc_props': ['current-speed = <115200>;'],
    },
    'timer0': {
        'handler': peripheral_handler,
        'compatible': 'litex,timer0',
        'node': 'timer',
    },
    'ethmac': {
        'handler': ethmac_handler,
        'alias': 'eth0',
        'compatible': 'litex,liteeth',
        'node': 'ethernet',
    },
    'ethptp': {
        'handler': ethptp_handler,
        'alias': 'ptp_clock0',
        'compatible': 'litex,liteeth-ptp-clock',
        'node': 'ptp_clock',
        # Not in every SoC, nor in every Zephyr tree: leave the node alone when not there.
        'disable_handler': False,
    },
    'ethphy': {
        'handler': ethphy_mdio_handler,
        'alias': 'mdio0',
        'compatible': 'litex,liteeth-mdio',
        'node': 'mdio',
        'soc_props': [
            '#address-cells = <1>;',
            '#size-cells = <0>;',
        ],
    },
    'spimaster': {
        'handler': spimaster_handler,
        'alias': 'spi0',
        'compatible': 'litex,spi',
        'node': 'spi',
        'soc_props': [
            '#address-cells = <1>;',
            '#size-cells = <0>;',
        ],
    },
    'spiflash': {
        'handler': spiflash_handler,
        'alias': 'spi1',
        'compatible': 'litex,spi-litespi',
        'node': 'spi',
        'soc_props': [
            '#address-cells = <1>;',
            '#size-cells = <0>;',
        ],
    },
    'sdcard': {
        'handler': peripheral_handler,
        'alias': 'sdhc0',
        'compatible': 'litex,mmc',
        'node': 'sdhc',
    },
    'i2c0': {
        'handler': i2c_handler,
        'compatible': 'litex,i2c',
        'node': 'i2c',
        'soc_props': [
            'clock-frequency = <100000>;',
            '#address-cells = <1>;',
            '#size-cells = <0>;',
        ],
    },
    'i2s_rx': {
        'handler': i2s_handler,
        'alias': 'i2s_rx0',
        'compatible': 'litex,i2s',
        'node': 'i2s_rx',
        'soc_props': [
            '#address-cells = <1>;',
            '#size-cells = <0>;',
        ],
    },
    'i2s_tx': {
        'handler': i2s_handler,
        'alias': 'i2s_tx0',
        'compatible': 'litex,i2s',
        'node': 'i2s_tx',
        'soc_props': [
            '#address-cells = <1>;',
            '#size-cells = <0>;',
        ],
    },
    'watchdog0': {
        'handler': peripheral_handler,
        'alias': 'wdt0',
        'compatible': 'litex,watchdog',
        'node': 'watchdog',
    },
    'mmcm': {
        'alias': 'clock0',
        'handler': peripheral_handler,
        'compatible': 'litex,clk',
        'node': 'clock',
        'soc_props': ['#clock-cells = <1>;'],
    },
    'main_ram': {
        'handler': ram_handler,
        'alias': 'ram0',
        'node': 'memory',
    },
    'identifier_mem': {
        'handler': peripheral_handler,
        'alias': 'dna0',
        'compatible': 'litex,dna0',
        'node': 'dna',
    },
    'prbs0': {
        'handler': peripheral_handler,
        'compatible': 'litex,prbs',
        'node': 'prbs',
    }
}


def _generate_config(csr):
    # Default CSR data width in zephyr is 32 bits.
    if csr['constants']['config_csr_data_width'] != 32:
        return ' -DCONFIG_LITEX_CSR_DATA_WIDTH={}'.format(
            csr['constants']['config_csr_data_width'],
        )
    return ''


def _has_numeric_suffix(name, prefix):
    if not name.startswith(prefix):
        return False
    return name[len(prefix):].isdigit()


def _copy_soc_template(overlay_handlers, template):
    parm = dict(overlay_handlers[template])
    parm.pop('alias', None)
    return parm


def _get_soc_node_handler(name, overlay_handlers):
    if name in overlay_handlers and 'compatible' in overlay_handlers[name]:
        return overlay_handlers[name]

    for prefix, template in [
        ('uart',      'uart'),
        ('timer',     'timer0'),
        ('i2c',       'i2c0'),
        ('spimaster', 'spimaster'),
        ('watchdog',  'watchdog0'),
        ('prbs',      'prbs0'),
    ]:
        if _has_numeric_suffix(name, prefix):
            return _copy_soc_template(overlay_handlers, template)

    return None


def _first_label(labels, prefix):
    for name, label in labels.items():
        if name == prefix or _has_numeric_suffix(name, prefix):
            return label
    return None


def _generate_system_clock(csr):
    node = csr['constants'].get('config_cpu_system_clock_node_ref')
    if node is None:
        return ''
    return '&{} {{\n'.format(node) + indent('clock-frequency = <{}>;\n'.format(
        csr['constants']['config_clock_frequency'])) + '};\n'


def _generate_riscv_intc(csr):
    # The PLIC and the machine timer are not CSR peripherals, so neither
    # reaches the handler table; they are memory regions the CPU declares.
    # Zephyr reads both from the devicetree and nowhere else, which is why a
    # board that states no addresses cannot be left to supply them.
    memories = csr.get('memories', {})
    dts = ''

    plic = memories.get('plic')
    if plic is not None:
        dts += '&intc0 {\n'
        dts += indent('reg = <0x{:x} 0x{:x}>;\n'.format(plic['base'], plic['size']))
        dts += '};\n'

    # mtime and mtimecmp sit at fixed offsets into the clint window.
    clint = memories.get('clint')
    if clint is not None:
        dts += '&mtimer {\n'
        dts += indent('reg = <0x{:x} 0x8>,\n'.format(clint['base'] + 0xbff8))
        dts += indent('      <0x{:x} 0x8>;\n'.format(clint['base'] + 0x4000))
        dts += indent('reg-names = "mtime", "mtimecmp";\n')
        dts += '};\n'

    return dts


def _generate_chosen(labels):
    dts = ''

    uart_label = _first_label(labels, 'uart')
    if uart_label is not None:
        dts += indent('zephyr,console = &{};\n'.format(uart_label), 2)
        dts += indent('zephyr,shell-uart = &{};\n'.format(uart_label), 2)
    if 'main_ram' in labels:
        dts += indent('zephyr,sram = &{};\n'.format(labels['main_ram']), 2)
    if 'prbs0' in labels:
        dts += indent('zephyr,entropy = &{};\n'.format(labels['prbs0']), 2)

    if dts == '':
        return ''
    return indent('chosen {\n') + dts + indent('};\n')


def _generate_aliases(labels):
    dts = ''

    if 'sdcard' in labels:
        dts += indent('sdhc0 = &{};\n'.format(labels['sdcard']), 2)
    if 'watchdog0' in labels:
        dts += indent('watchdog0 = &{};\n'.format(labels['watchdog0']), 2)

    if dts == '':
        return ''
    return indent('aliases {\n') + dts + indent('};\n')


def _generate_memory_node(csr, overlay_handlers):
    if 'main_ram' not in csr.get('memories', {}):
        return ''

    label = overlay_handlers['main_ram'].get('alias', 'main_ram')
    base  = csr['memories']['main_ram']['base']
    size  = csr['memories']['main_ram']['size']

    dts  = indent('{}: memory@{:x} {{\n'.format(label, base))
    dts += indent('device_type = "memory";\n', 2)
    dts += indent('reg = <0x{:x} 0x{:x}>;\n'.format(base, size), 2)
    dts += indent('};\n')
    return dts


def _generate_soc_node(name, parm, csr):
    label = parm.get('alias', name)
    node  = parm.get('node', name)
    base  = csr['csr_bases'][name]

    dts  = indent('{}: {}@{:x} {{\n'.format(label, node, base), 2)
    dts += dts_compatible(parm['compatible'], 3)
    dts += dts_interrupt_parent(name, csr, 3)

    node_body = parm['handler'](name, parm, csr).rstrip()
    if node_body:
        dts += indent_all(node_body, 2) + '\n'

    for prop in parm.get('soc_props', []):
        dts += indent(prop + '\n', 3)
    dts += dts_status(3)
    dts += indent('};\n', 2)
    return dts


def _generate_soc_bus_start():
    dts  = indent('soc {\n')
    dts += dts_compatible('simple-bus', 2)
    dts += indent('#address-cells = <1>;\n', 2)
    dts += indent('#size-cells = <1>;\n', 2)
    dts += indent('ranges;\n', 2)
    return dts


def _generate_code_partition(csr):
    """Update the existing code partition when the BIOS jumps into the ROM window."""
    boot_address = csr.get('constants', {}).get('rom_boot_address')
    rom = csr.get('memories', {}).get('rom')
    if boot_address is None or rom is None:
        return ''
    offset = boot_address - rom['base']
    if not 0 <= offset < rom['size']:
        # ROM_BOOT_ADDRESS can also select a program loaded into RAM.
        return ''
    return '&code_partition {{\n    reg = <0x{:x} 0x{:x}>;\n}};\n'.format(
        offset, rom['size'] - offset)


def generate_soc_nodes_dts_config(csr, overlay_handlers):
    dts = ''
    labels = {}
    soc_nodes = []

    if 'cpu' in overlay_handlers:
        print('Generating SoC node overlay for: cpu')
        dts += dts_open('cpu', overlay_handlers['cpu'])
        dts += overlay_handlers['cpu']['handler']('cpu', overlay_handlers['cpu'], csr)
        dts += dts_close()

    if 'main_ram' in csr.get('memories', {}):
        labels['main_ram'] = overlay_handlers['main_ram'].get('alias', 'main_ram')

    for name in csr['csr_bases'].keys():
        parm = _get_soc_node_handler(name, overlay_handlers)
        if parm is None:
            print('No SoC node handler for:', name, 'at', hex(csr['csr_bases'][name]))
            continue
        print('Generating SoC node for:', name)
        labels[name] = parm.get('alias', name)
        soc_nodes.append((name, parm))

    dts += '/ {\n'
    dts += _generate_chosen(labels)
    dts += _generate_aliases(labels)
    dts += _generate_memory_node(csr, overlay_handlers)

    if soc_nodes:
        dts += _generate_soc_bus_start()
        for name, parm in soc_nodes:
            try:
                dts += _generate_soc_node(name, parm, csr)
            except KeyError as e:
                print('  dtsi key', e, 'not found, skip', name)
        dts += indent('};\n')

    dts += '};\n'
    dts += _generate_system_clock(csr)
    dts += _generate_riscv_intc(csr)
    dts += _generate_code_partition(csr)
    return dts, _generate_config(csr)


def generate_dts_config(csr, overlay_handlers, generate_soc_nodes=False):
    if generate_soc_nodes:
        return generate_soc_nodes_dts_config(csr, overlay_handlers)

    dts = cnf = ''

    for name, parm in overlay_handlers.items():
        print('Generating overlay for:', name)
        enable = 'y'
        dtsi = dts_open(name, parm)

        try:
            dtsi += parm['handler'](name, parm, csr)
        except KeyError as e:
            enable = 'n'
            if parm.get('disable_handler', True):
                print('  dtsi key', e, 'not found, disable', name)
                dtsi += disabled_handler(name, parm, csr)
            else:
                print('  dtsi key', e, 'not found, skip', name)
                continue
        
        dtsi += dts_close()
        dts += dtsi
        if 'config_entry' in parm:
            cnf += ' -DCONFIG_' + parm['config_entry'] + '=' + enable

    for name, value in csr['csr_bases'].items():
        if name not in overlay_handlers.keys():
            print('No overlay handler for:', name, 'at', hex(value))

    dts += _generate_system_clock(csr)
    dts += _generate_riscv_intc(csr)
    cnf += _generate_config(csr)
    dts += _generate_code_partition(csr)
    return dts, cnf


# helpers
def print_or_save(filepath, lines):
    """ Prints given string on standard output or to the file.

    Args:
        filepath (string): path to the file lines should be written to
                           or '-' to write to a standard output
        lines (string): content to be printed/written
    """
    if filepath == '-' or filepath is None:
        print(lines)
    else:
        with open(filepath, 'w') as f:
            f.write(lines)


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument('conf_file',
                        help='JSON configuration generated by LiteX')
    parser.add_argument('--dts', action='store', required=True,
                        help='Output DTS overlay file')
    parser.add_argument('--config', action='store',
                        help='Output config overlay file')
    parser.add_argument('--generate-soc-nodes', action='store_true',
                        help=(
                            'Generate real /soc nodes instead of patching '
                            'existing Zephyr labels'
                        ))
    return parser.parse_args()


def main():
    args = parse_args()

    with open(args.conf_file) as f:
        csr = json.load(f)
    dts, config = generate_dts_config(csr, _overlay_handlers, args.generate_soc_nodes)

    print_or_save(args.dts, dts)
    print_or_save(args.config, config)


if __name__ == '__main__':
    main()
