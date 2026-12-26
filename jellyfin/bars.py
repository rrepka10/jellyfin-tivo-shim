"""Adds black bars to MPEG-2 video that doesn't fill the screen, without
converting it again.

The TiVo makes every video fill the screen, whatever shape it is. So a picture
of another shape has to arrive inside a full-size one. MPEG-2 pictures are made
of 16x16 pixel blocks, in rows called slices. This moves the slices to the
middle of a larger picture, and writes black slices around them.
"""
import struct

WIDTH, HEIGHT = 1280, 720

# How far along a row the next coded block is (ISO 13818-2, table B-1)
STEPS = dict((n + 1, code) for n, code in enumerate(
    '1 011 010 0011 0010 00011 00010 0000111 0000110 00001011 00001010 '
    '00001001 00001000 00000111 00000110 0000010111 0000010110 0000010101 '
    '0000010100 0000010011 0000010010 00000100011 00000100010 00000100001 '
    '00000100000 00000011111 00000011110 00000011101 00000011100 00000011011 '
    '00000011010 00000011001 00000011000'.split()))
CODES = dict((code, n) for n, code in STEPS.items())
STEP_33 = '00000001000'
# Table B-12, for the brightness sizes needed here
BRIGHTNESS_SIZE = {7: '111110', 8: '1111110', 9: '11111110', 10: '111111110'}


class Unsupported(Exception):
    pass


def step(n):
    return STEP_33 * ((n - 1) // 33) + STEPS[(n - 1) % 33 + 1]


def to_bytes(bits):
    bits += '0' * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, 'big')


def nearest(value, unit):
    """The nearest multiple of unit. round() would take halves either way."""
    return int(value / unit + 0.5) * unit


def shape(width, height, ratio=None):
    """The size to ask Jellyfin for: as large as fits, in whole blocks."""
    ratio = ratio or width / height
    if ratio >= WIDTH / HEIGHT:
        return WIDTH, max(min(nearest(WIDTH / ratio, 16), HEIGHT), 16)
    return max(min(nearest(HEIGHT * ratio, 32), WIDTH), 32), HEIGHT


class Bars:
    """add() takes one coded picture, with any headers before it, and returns
    it with bars around it. A kind of video it can't handle is left alone."""
    def __init__(self):
        self.columns = self.rows = 0    # size of the original, in blocks
        self.left = self.right = self.top = self.bottom = 0
        self.black = {}
        self.problem = None

    def add(self, data):
        if self.problem is None:
            try:
                return self.add_bars(data)
            except Unsupported as msg:
                self.problem = str(msg)
        return data

    def add_bars(self, data):
        marks = []
        i = data.find(b'\0\0\1')
        while i >= 0 and i + 3 < len(data):
            marks.append(i)
            i = data.find(b'\0\0\1', i + 3)
        out = [data[:marks[0]]] if marks else [data]
        row = None
        for n, i in enumerate(marks):
            end = marks[n + 1] if n + 1 < len(marks) else len(data)
            part = data[i:end]
            code = part[3]
            if code == 0xb3:
                part = self.sequence(part)
            elif code == 0xb5:
                part = self.extension(part)
            elif code == 0:
                self.kind = part[5] >> 3 & 7
            elif 1 <= code <= 0xaf and self.padded():
                if row is None:
                    for r in range(self.top):
                        out.append(self.bar(r, 0, WIDTH // 16))
                if code != row:
                    self.end_row(out, row)
                    row = code
                    if self.left:
                        out.append(self.bar(self.top + row - 1, 0, self.left))
                part = self.move(part, code + self.top)
            out.append(part)
        if row is not None:
            self.end_row(out, row)
            for r in range(self.top + self.rows, HEIGHT // 16):
                out.append(self.bar(r, 0, WIDTH // 16))
        return b''.join(out)

    def padded(self):
        return self.left or self.right or self.top or self.bottom

    def end_row(self, out, row):
        if row is not None and self.right:
            out.append(self.bar(self.top + row - 1, self.left + self.columns,
                                self.right))

    def sequence(self, part):
        size = struct.unpack('>I', b'\0' + part[4:7])[0]
        width, height = size >> 12, size & 0xfff
        if width > WIDTH or height > HEIGHT:
            raise Unsupported('%dx%d' % (width, height))
        self.columns = (width + 15) // 16
        self.rows = (height + 15) // 16
        spare = WIDTH // 16 - self.columns
        self.left = spare // 2
        self.right = spare - self.left
        spare = HEIGHT // 16 - self.rows
        self.top = spare // 2
        self.bottom = spare - self.top
        if not self.padded():
            return part
        return part[:4] + struct.pack('>I', WIDTH << 12 | HEIGHT)[1:] + part[7:]

    def extension(self, part):
        kind = part[4] >> 4
        if not self.padded():
            return part
        if kind == 1 and not part[5] & 8:
            raise Unsupported('interlaced')
        elif kind == 2:         # the size to show
            at = 8 if part[4] & 1 else 5
            size = WIDTH << 18 | 1 << 17 | HEIGHT << 3
            return part[:at] + struct.pack('>I', size) + part[at + 4:]
        elif kind == 8:         # how this picture is coded
            b2, b3 = part[6], part[7]
            if b2 & 3 != 3 or b3 & 32:
                raise Unsupported('fields')
            self.coding = (b2 >> 2 & 3, b3 >> 6 & 1, b3 >> 3 & 1)
        return part

    def move(self, part, code):
        """Move a slice down, and right."""
        head = part[:3] + bytes([code])
        if not self.left:
            return head + part[4:]
        start = '{0:032b}'.format(struct.unpack('>I', part[4:8])[0])
        if start[5] != '0':
            raise Unsupported('slice header')
        for size in range(1, 12):
            if start[6:6 + size] in CODES:
                break
        else:
            raise Unsupported('slice position')
        new = start[:6] + step(CODES[start[6:6 + size]] + self.left)
        length = (len(part) - 4) * 8 - 6 - size
        rest = int.from_bytes(part[4:], 'big') & (1 << length) - 1
        spare = -(len(new) + length) % 8
        value = (int(new, 2) << length | rest) << spare
        return head + value.to_bytes((len(new) + length + spare) // 8, 'big')

    def bar(self, row, column, count):
        key = self.kind, self.coding, column, count
        if key not in self.black:
            self.black[key] = to_bytes(self.black_slice(column, count))
        return b'\0\0\1' + bytes([row + 1]) + self.black[key]

    def black_slice(self, column, count):
        precision, simple, table = self.coding
        bits = '00001' + '0' + step(column + 1)
        if self.kind == 1:
            # Black, then the same again for every other block.
            end = '0110' if table else '10'
            size = 7 + precision
            value = (1 << size) - 1 - (112 << precision)
            first = BRIGHTNESS_SIZE[size] + '{0:0{1}b}'.format(value, size)
            kind = '1' if simple else '10'
            colour = ('00' + end) * 2
            same = '100' + end
            return (bits + kind + first + end + same * 3 + colour +
                    ('1' + kind + same * 4 + colour) * (count - 1))
        # Copy the black from the picture before. Only the ends are written.
        block = {2: '001', 3: '0010'}.get(self.kind)
        if block is None:
            raise Unsupported('picture type')
        block += ('' if simple else '10') + '11'
        bits += block
        if count > 1:
            bits += step(count - 1) + block
        return bits
