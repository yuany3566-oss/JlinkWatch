import io
import math
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from elftools.elf.elffile import ELFFile
from elftools.dwarf.dwarf_expr import DWARFExprParser


@dataclass
class Node:
    name: str
    address: int
    die: object
    bit_size: int = 0
    bit_offset: int = 0
    dims: tuple = ()


class Symbols:
    def __init__(self, path):
        self.path = str(path)
        self.stream = io.BytesIO(Path(path).read_bytes())
        self.elf = ELFFile(self.stream)
        if not self.elf.has_dwarf_info():
            raise ValueError('文件不包含 DWARF 调试信息，请使用带调试信息的 AXF / ELF。')
        sections = list(self.elf.iter_sections())
        writable = {index: section for index, section in enumerate(sections)
                    if section['sh_flags'] & 7 == 3 and section['sh_size']}
        self.writable_ranges = tuple(
            (section['sh_addr'], section['sh_addr'] + section['sh_size'])
            for section in writable.values()
        )
        self.writable_axf_objects = self.axf_objects(sections, writable) if self.elf['e_machine'] == 'EM_ARM' else {}
        self.dwarf = self.elf.get_dwarf_info()
        self.expr = DWARFExprParser(self.dwarf.structs)
        self.variables = {}
        self.by_name = {}
        for cu in self.dwarf.iter_CUs():
            source = self.name(cu.get_top_DIE()).replace('\\', '/').rsplit('/', 1)[-1]
            for die in cu.iter_DIEs():
                if die.tag != 'DW_TAG_variable':
                    continue
                name = self.name(die)
                location = die.attributes.get('DW_AT_location')
                if not name or location is None or not isinstance(location.value, (list, bytes)):
                    continue
                try:
                    ops = self.expr.parse_expr(location.value)
                    if len(ops) != 1 or ops[0].op_name != 'DW_OP_addr':
                        continue
                    typ = die.get_DIE_from_attribute('DW_AT_type')
                    node = Node(name, ops[0].args[0], typ)
                    self.by_name.setdefault(name, []).append(node)
                    self.variables[source + '::' + name] = node
                except (KeyError, ValueError):
                    continue
        for name, nodes in self.by_name.items():
            if len(nodes) == 1:
                self.variables[name] = nodes[0]
        if not self.variables:
            raise ValueError('没有找到具有固定地址的变量。')

    @staticmethod
    def axf_objects(sections, writable):
        # Keil 压缩初始化数据时，RW 节的文件长度可能小于 RAM 中展开后的长度。
        # 对 RW 节与同名 ZI 节之间的范围，只认可符号表内有明确起止地址的对象。
        gaps = {}
        for index, section in writable.items():
            if section['sh_type'] != 'SHT_PROGBITS':
                continue
            end = section['sh_addr'] + section['sh_size']
            next_zi = min((zi['sh_addr'] for zi in writable.values()
                           if zi['sh_type'] == 'SHT_NOBITS' and zi.name == section.name
                           and zi['sh_addr'] >= end), default=end)
            if next_zi > end:
                gaps[index] = (section['sh_addr'], next_zi)
        objects = {}
        if not gaps:
            return objects
        for table in sections:
            if table['sh_type'] != 'SHT_SYMTAB':
                continue
            for symbol in table.iter_symbols():
                if symbol['st_info']['type'] != 'STT_OBJECT':
                    continue
                bounds = gaps.get(symbol['st_shndx'])
                address, size = symbol['st_value'], symbol['st_size']
                if bounds and size and bounds[0] <= address < address + size <= bounds[1]:
                    key = (symbol.name, address)
                    objects[key] = max(objects.get(key, 0), size)
        return objects

    @staticmethod
    def name(die):
        attr = die.attributes.get('DW_AT_name')
        return attr.value.decode('utf-8', 'replace') if attr else ''

    @staticmethod
    def base(die):
        seen = set()
        while die.tag in ('DW_TAG_typedef', 'DW_TAG_volatile_type', 'DW_TAG_const_type', 'DW_TAG_restrict_type'):
            if die.offset in seen or 'DW_AT_type' not in die.attributes:
                break
            seen.add(die.offset)
            die = die.get_DIE_from_attribute('DW_AT_type')
        return die

    def dimensions(self, die):
        dims = []
        for child in die.iter_children():
            if child.tag == 'DW_TAG_subrange_type':
                attrs = child.attributes
                if 'DW_AT_count' in attrs:
                    dims.append(int(attrs['DW_AT_count'].value))
                elif 'DW_AT_upper_bound' in attrs:
                    dims.append(int(attrs['DW_AT_upper_bound'].value) - int(attrs.get('DW_AT_lower_bound').value if attrs.get('DW_AT_lower_bound') else 0) + 1)
                else:
                    dims.append(0)
        return tuple(dims)

    def size(self, node):
        die = self.base(node.die)
        if node.dims:
            result = self.size(Node('', 0, node.die))
            for n in node.dims:
                result *= n
            return result
        attr = die.attributes.get('DW_AT_byte_size')
        if attr:
            return int(attr.value)
        if die.tag == 'DW_TAG_pointer_type':
            return self.elf.elfclass // 8
        if die.tag == 'DW_TAG_array_type':
            result = self.size(Node('', 0, die.get_DIE_from_attribute('DW_AT_type')))
            for n in self.dimensions(die):
                result *= n
            return result
        raise ValueError('类型大小不可用')

    def type_name(self, node):
        if node.dims:
            return self.type_name(Node('', 0, node.die)) + ''.join(f'[{n}]' for n in node.dims)
        die = node.die
        if self.name(die):
            return self.name(die)
        die = self.base(die)
        if die.tag == 'DW_TAG_array_type':
            elem = die.get_DIE_from_attribute('DW_AT_type')
            return self.type_name(Node('', 0, elem)) + ''.join(f'[{n}]' for n in self.dimensions(die))
        if die.tag == 'DW_TAG_pointer_type':
            return (self.type_name(Node('', 0, die.get_DIE_from_attribute('DW_AT_type'))) if 'DW_AT_type' in die.attributes else 'void') + '*'
        return self.name(die) or die.tag.removeprefix('DW_TAG_').removesuffix('_type')

    def compound(self, node):
        return bool(node.dims) or self.base(node.die).tag in ('DW_TAG_array_type', 'DW_TAG_structure_type', 'DW_TAG_union_type')

    def children(self, node, start=0, limit=128):
        die = self.base(node.die)
        if node.dims or die.tag == 'DW_TAG_array_type':
            dims = node.dims or self.dimensions(die)
            element = node.die if node.dims else die.get_DIE_from_attribute('DW_AT_type')
            if not dims:
                return [], 0
            stride = self.size(Node('', 0, element, dims=dims[1:]))
            children = [Node(f'[{i}]', node.address + i * stride, element, dims=dims[1:]) for i in range(start, min(start + limit, dims[0]))]
            return children, dims[0]
        children = []
        for member in die.iter_children():
            if member.tag != 'DW_TAG_member' or 'DW_AT_type' not in member.attributes:
                continue
            attr = member.attributes.get('DW_AT_data_member_location')
            offset = 0
            if attr:
                if isinstance(attr.value, int):
                    offset = attr.value
                else:
                    ops = self.expr.parse_expr(attr.value)
                    if len(ops) == 1 and ops[0].op_name in ('DW_OP_plus_uconst', 'DW_OP_constu'):
                        offset = ops[0].args[0]
                    else:
                        raise ValueError('不支持该成员的位置表达式')
            child = Node(self.name(member) or '<anonymous>', node.address + offset, member.get_DIE_from_attribute('DW_AT_type'))
            if 'DW_AT_bit_size' in member.attributes:
                child.bit_size = member.attributes['DW_AT_bit_size'].value
                if 'DW_AT_data_bit_offset' in member.attributes:
                    bits = member.attributes['DW_AT_data_bit_offset'].value
                    child.address = node.address + bits // 8
                    child.bit_offset = bits % 8
                elif 'DW_AT_bit_offset' in member.attributes:
                    bits = member.attributes['DW_AT_bit_offset'].value
                    child.bit_offset = self.size(child) * 8 - bits - child.bit_size if self.elf.little_endian else bits
            children.append(child)
        return children[start:start + limit], len(children)

    @staticmethod
    def expression_root(expression):
        match = re.match(r'^(?:[^:\[\]]+::)?[^.\[\]:]+', expression)
        if not match:
            raise ValueError('请输入变量名')
        return match[0]

    def resolve(self, expression, *, writable=False):
        expression = expression.strip()
        name = self.expression_root(expression)
        if name not in self.variables:
            if name in self.by_name:
                raise ValueError('存在同名静态变量，请使用 文件名.c::变量名')
            raise ValueError('未找到变量或变量已被优化')
        source = self.variables[name]
        node = Node(source.name, source.address, source.die)
        tail = expression[len(name):]
        while tail:
            if writable and self.is_const(node.die):
                raise ValueError('变量或其所属对象为 const。')
            match = re.match(r'^(?:\.([A-Za-z_]\w*)|\[(\d+)\])', tail)
            if not match:
                raise ValueError('表达式支持变量、.成员和[下标]')
            if match[2] is not None:
                index = int(match[2])
                if not node.dims and self.base(node.die).tag != 'DW_TAG_array_type':
                    raise ValueError('该对象不是数组')
                children, count = self.children(node, index, 1)
                if index >= count:
                    raise ValueError('数组下标越界')
                node = children[0]
            else:
                children, _ = self.children(node, 0, 10000)
                node = next((v for v in children if v.name == match[1]), None)
                if node is None:
                    raise ValueError('结构体成员不存在')
            tail = tail[len(match[0]):]
        return node

    @staticmethod
    def is_const(die):
        seen = set()
        while die.tag in ('DW_TAG_typedef', 'DW_TAG_volatile_type', 'DW_TAG_const_type', 'DW_TAG_restrict_type'):
            if die.tag == 'DW_TAG_const_type':
                return True
            if die.offset in seen or 'DW_AT_type' not in die.attributes:
                break
            seen.add(die.offset)
            die = die.get_DIE_from_attribute('DW_AT_type')
        return False

    @staticmethod
    def encoding(die):
        attribute = die.attributes.get('DW_AT_encoding')
        if attribute is not None:
            return attribute.value
        if die.tag == 'DW_TAG_enumeration_type':
            if 'DW_AT_type' in die.attributes:
                return Symbols.encoding(Symbols.base(die.get_DIE_from_attribute('DW_AT_type')))
            return 5 if any(child.attributes['DW_AT_const_value'].value < 0
                            for child in die.iter_children() if child.tag == 'DW_TAG_enumerator') else 7
        return None

    def write_target(self, expression):
        node = self.resolve(expression, writable=True)
        die = self.base(node.die)
        if self.is_const(node.die):
            raise ValueError('变量为 const。')
        if node.bit_size or self.compound(node) or die.tag not in ('DW_TAG_base_type', 'DW_TAG_enumeration_type'):
            raise ValueError('请选择可独立写入的标量变量、数组元素或结构体成员。')
        size = self.size(node)
        encoding = self.encoding(die)
        if (size not in (1, 2, 4, 8) or encoding not in (2, 4, 5, 6, 7, 8)
                or (encoding == 4 and size not in (4, 8))):
            raise ValueError('该变量的类型或宽度不支持写入。')
        # 仅写入固件声明的可写内存段，并排除 Flash、外设与系统控制区。
        end = node.address + size
        if not 0x10000000 <= node.address < end <= 0x40000000:
            raise ValueError('变量不在 AXF / ELF 声明的可写 RAM 段内。')
        if not any(start <= node.address and end <= stop for start, stop in self.writable_ranges):
            root = self.variables[self.expression_root(expression.strip())]
            size_in_table = self.writable_axf_objects.get((root.name, root.address), 0)
            if not root.address <= node.address < end <= root.address + size_in_table:
                raise ValueError('变量不在 AXF / ELF 声明的可写 RAM 段内。')
        return node, die, size, encoding

    def encode_write(self, expression, value):
        node, die, size, encoding = self.write_target(expression)
        order = 'little' if self.elf.little_endian else 'big'
        if encoding == 4:
            try:
                numeric = float(value)
                if isinstance(value, bool) or not math.isfinite(numeric):
                    raise ValueError
                return node, struct.pack(('<' if order == 'little' else '>') + ('f' if size == 4 else 'd'), numeric)
            except (ValueError, OverflowError, TypeError) as exc:
                raise ValueError('请输入目标浮点类型范围内的有限数值。') from exc

        if isinstance(value, str):
            text = value.strip()
            if encoding == 2 and text.lower() in ('true', 'false'):
                value = text.lower() == 'true'
            else:
                if die.tag == 'DW_TAG_enumeration_type':
                    for child in die.iter_children():
                        if child.tag == 'DW_TAG_enumerator' and self.name(child) == text:
                            text = str(child.attributes['DW_AT_const_value'].value)
                            break
                if not re.fullmatch(r'[+-]?(?:[0-9]+|0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+)', text):
                    raise ValueError('请输入整数或该类型的枚举名称。')
                value = int(text, 10 if re.fullmatch(r'[+-]?[0-9]+', text) else 0)
        if encoding == 2:
            if type(value) not in (bool, int) or value not in (0, 1):
                raise ValueError('布尔值仅接受 true、false、0 或 1。')
        elif type(value) is not int:
            raise ValueError('请输入整数或该类型的枚举名称。')
        signed = encoding in (5, 6)
        try:
            return node, value.to_bytes(size, order, signed=signed)
        except OverflowError as exc:
            bits = size * 8
            low = -(1 << (bits - 1)) if signed else 0
            high = (1 << (bits - int(signed))) - 1
            raise ValueError(f'数值超出变量范围 {low}～{high}。') from exc

    def decode(self, node, data):
        die = self.base(node.die)
        order = 'little' if self.elf.little_endian else 'big'
        raw = int.from_bytes(data, order)
        encoding = self.encoding(die)
        if node.bit_size:
            raw = (raw >> node.bit_offset) & ((1 << node.bit_size) - 1)
            if encoding in (5, 6) and raw & (1 << (node.bit_size - 1)):
                raw -= 1 << node.bit_size
            return str(raw), raw
        if die.tag == 'DW_TAG_pointer_type':
            return f'0x{raw:08X}', None
        if encoding == 4:
            if len(data) not in (4, 8):
                return '<不支持的浮点类型>', None
            value = struct.unpack(('<' if order == 'little' else '>') + ('f' if len(data) == 4 else 'd'), data)[0]
            return f'{value:.8g}', value
        value = int.from_bytes(data, order, signed=encoding in (5, 6))
        if die.tag == 'DW_TAG_enumeration_type':
            for child in die.iter_children():
                if child.tag == 'DW_TAG_enumerator' and child.attributes['DW_AT_const_value'].value == value:
                    return f'{self.name(child)} ({value})', value
        if die.tag not in ('DW_TAG_base_type', 'DW_TAG_enumeration_type'):
            return '<不支持的类型>', None
        return str(value), value

    def flash_regions(self):
        for section in self.elf.iter_sections():
            if section['sh_type'] != 'SHT_NOBITS' and section['sh_flags'] & 2:
                address = section['sh_addr']
                if 0x08000000 <= address < 0x10000000 and section['sh_size']:
                    yield address, section.data()
