from dataclasses import dataclass, field
from pathlib import Path
import copy
import xml.etree.ElementTree as ET


def _number(text, default=0):
    if text is None or not text.strip():
        return default
    value = text.strip()
    if value.startswith('#'):
        return int(value[1:], 2)
    return int(value, 0)


def _text(element, name, default=''):
    child = element.find(name)
    return child.text.strip() if child is not None and child.text else default


@dataclass
class SvdNode:
    name: str
    kind: str
    description: str = ''
    address: int = 0
    bits: int = 32
    bit_offset: int = 0
    bit_width: int = 0
    access: str = 'read-write'
    read_action: str = ''
    children: list = field(default_factory=list)
    display_hex: bool = True

    @property
    def readable(self):
        return self.kind in ('register', 'field') and self.access != 'write-only' and not self.read_action

    @property
    def byte_size(self):
        return max(1, (self.bits + 7) // 8)

    def decode(self, data):
        value = int.from_bytes(data, 'little', signed=False)
        width = self.bits
        if self.kind == 'field':
            value = (value >> self.bit_offset) & ((1 << self.bit_width) - 1)
            width = self.bit_width
        if self.display_hex:
            text = f'0x{value:0{max(1, (width + 3) // 4)}X}'
        else:
            text = str(value)
        return text, value


class SvdDatabase:
    def __init__(self, path):
        self.path = Path(path)
        # 部分厂商 SVD 在 XML 声明前带空格，先清理文件头再解析。
        root = ET.fromstring(self.path.read_bytes().lstrip())
        self.device_name = _text(root, 'name', self.path.stem)
        self.default_bits = _number(_text(root, 'size', '32'), 32)
        self.peripherals = self._parse_peripherals(root)

    def _parse_peripherals(self, root):
        elements = root.findall('./peripherals/peripheral')
        definitions = {}
        nodes = []
        for element in elements:
            name = _text(element, 'name')
            derived = element.get('derivedFrom')
            if derived:
                if derived not in definitions:
                    raise ValueError(f'SVD 外设继承目标不存在：{derived}')
                node = copy.deepcopy(definitions[derived])
                node.name = name
                node.description = _text(element, 'description', node.description)
                old_base = node.address
                node.address = _number(_text(element, 'baseAddress'), node.address)
                delta = node.address - old_base
                self._move_children(node.children, delta)
            else:
                base = _number(_text(element, 'baseAddress'))
                bits = _number(_text(element, 'size'), self.default_bits)
                access = _text(element, 'access', 'read-write')
                registers = []
                register_parent = element.find('registers')
                if register_parent is not None:
                    for register in register_parent.findall('register'):
                        registers.append(self._parse_register(register, base, bits, access))
                node = SvdNode(name=name, kind='peripheral', description=_text(element, 'description'),
                               address=base, bits=bits, access=access, children=registers)
            definitions[name] = node
            nodes.append(node)
        return nodes

    def _parse_register(self, element, base, default_bits, default_access):
        name = _text(element, 'name')
        bits = _number(_text(element, 'size'), default_bits)
        access = _text(element, 'access', default_access)
        address = base + _number(_text(element, 'addressOffset'))
        read_action = _text(element, 'readAction')
        node = SvdNode(name=name, kind='register', description=_text(element, 'description'),
                       address=address, bits=bits, access=access, read_action=read_action)
        fields = element.find('fields')
        if fields is not None:
            for item in fields.findall('field'):
                field_access = _text(item, 'access', access)
                offset = _number(_text(item, 'bitOffset'))
                width = _number(_text(item, 'bitWidth'), 1)
                if item.find('bitRange') is not None:
                    high, low = _text(item, 'bitRange').strip('[]').split(':')
                    offset = _number(low)
                    width = _number(high) - offset + 1
                node.children.append(SvdNode(name=_text(item, 'name'), kind='field',
                    description=_text(item, 'description'), address=address, bits=bits,
                    bit_offset=offset, bit_width=width, access=field_access,
                    read_action=_text(item, 'readAction', read_action)))
        return node

    def _move_children(self, nodes, delta):
        for node in nodes:
            node.address += delta
            self._move_children(node.children, delta)

    def compound(self, node):
        return node.kind in ('peripheral', 'register') and bool(node.children)

    def children(self, node, start=0, limit=128):
        children = node.children[start:] if not limit else node.children[start:start + limit]
        return children, len(node.children)

    def type_name(self, node):
        if node.kind == 'peripheral':
            return '外设'
        if node.kind == 'register':
            access = {'read-only': 'RO', 'write-only': 'WO', 'read-write': 'R/W'}.get(node.access, node.access)
            return f'寄存器 U{node.bits} · {access}'
        high = node.bit_offset + node.bit_width - 1
        location = str(node.bit_offset) if node.bit_width == 1 else f'{high}:{node.bit_offset}'
        return f'位域 [{location}]'

    def set_display_hex(self, enabled):
        def apply(nodes):
            for node in nodes:
                node.display_hex = enabled
                apply(node.children)
        apply(self.peripherals)
