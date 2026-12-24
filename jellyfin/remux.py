"""Repacks an MPEG transport stream (MPEG-2 video and AC3 sound) as a program
stream, without converting anything.

Jellyfin can make program streams itself, but when the picture gets busy its
sound falls seconds behind the picture in the file, and the TiVo goes silent.
Here each piece of sound is always placed just ahead of when it is needed.

Every pack is exactly 2048 bytes, like the files the TiVo plays well. With
packs of other sizes in between, its picture tore and its sound was choppy.
"""
import collections
import struct

import bars

PACK = 2048             # bytes in each pack, as on a DVD
MUX_RATE = 15000000     # bits per second; well above what the video needs
VIDEO_LEAD = 54000      # how early each stream arrives, in 1/90000 s
AUDIO_LEAD = 11520
AC3_TIME = 2880         # how long one 48 kHz AC3 frame lasts
MAX_WAIT = 32 << 20     # give up waiting for the other stream after this much
AC3_KBPS = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320,
            384, 448, 512, 576, 640)


def read_time(data, i):
    a, b, c = struct.unpack('>BHH', data[i:i + 5])
    return (a >> 1 & 7) << 30 | (b >> 1) << 15 | c >> 1


def write_time(mark, value):
    return struct.pack('>BHH', mark << 4 | (value >> 30 & 7) << 1 | 1,
                       (value >> 15 & 0x7fff) << 1 | 1,
                       (value & 0x7fff) << 1 | 1)


def ac3_frames(data):
    """Where each 48 kHz AC3 frame starts in a piece of sound."""
    starts = []
    i = 0
    while data[i:i + 2] == '\x0b\x77' and i + 5 <= len(data):
        starts.append(i)
        code = (ord(data[i + 4]) & 63) >> 1
        if code >= len(AC3_KBPS):
            break
        i += AC3_KBPS[code] * 4
    return starts


class Queue:
    """Pictures, or frames of sound, waiting to be sent."""
    def __init__(self):
        self.units = collections.deque()    # (when to send, pts, dts, data)
        self.position = 0                   # how much of the first has gone
        self.size = 0

    def add(self, when, pts, dts, data):
        if data:
            self.units.append((when, pts, dts, data))
            self.size += len(data)

    def take(self, room, more, sound):
        """Up to room bytes, and where in them units start. Unless more is
        set, stops at the end of the first unit."""
        # A time belongs to the first unit that starts in a pack. To keep that
        # clear, don't start one so near the end that its header is split, or
        # start a second picture.
        margin = sound and 16 or 200
        chunks = []
        starts = []
        got = 0
        while self.units and got < room:
            data = self.units[0][3]
            if self.position == 0:
                if got and (room - got < margin or (starts and not sound)):
                    break
                starts.append(got)
            chunk = data[self.position:self.position + room - got]
            chunks.append(chunk)
            got += len(chunk)
            self.position += len(chunk)
            if self.position == len(data):
                self.units.popleft()
                self.position = 0
                if not more:
                    break
        self.size -= got
        return ''.join(chunks), starts


class Remuxer:
    """feed() takes transport stream bytes and returns program stream bytes.
    finish() returns whatever is left."""
    def __init__(self):
        self.rest = ''
        self.pmt = self.video = self.audio = None
        self.parts = {}         # pid -> pieces of the unit being collected
        self.queues = {}        # pid -> Queue
        self.packs = 0
        self.bars = bars.Bars()
        self.clock = None

    def feed(self, data):
        data = self.rest + data
        i = 0
        end = len(data) - 187
        while i < end:
            if data[i] != 'G':
                i = data.find('G', i + 1)
                if i < 0:
                    i = len(data)
                continue
            self.packet(data, i)
            i += 188
        self.rest = data[i:]
        return self.drain(False)

    def finish(self):
        for pid in (self.video, self.audio):
            self.unit(pid)
        out = self.drain(True)
        return out and out + '\0\0\1\xb9'

    def packet(self, data, i):
        b1, b2, b3 = struct.unpack('BBB', data[i + 1:i + 4])
        pid = (b1 & 31) << 8 | b2
        start = b1 & 64
        body = i + 4
        if b3 & 32:
            body += 1 + ord(data[body])
        if not b3 & 16 or body >= i + 188:
            return
        if pid == self.video or pid == self.audio:
            if start:
                self.unit(pid)
                self.parts[pid] = []
            if pid in self.parts:
                self.parts[pid].append(data[body:i + 188])
        elif start and pid == 0 and self.pmt is None:
            table = body + 1 + ord(data[body])
            for j in range(table + 8, i + 184, 4):
                number, where = struct.unpack('>HH', data[j:j + 4])
                if number:
                    self.pmt = where & 0x1fff
                    break
        elif start and pid == self.pmt and self.video is None:
            self.read_pmt(data[body + 1 + ord(data[body]):i + 188])

    def read_pmt(self, table):
        size = struct.unpack('>H', table[1:3])[0] & 0xfff
        j = 12 + (struct.unpack('>H', table[10:12])[0] & 0xfff)
        while j + 5 <= min(size - 1, len(table)):
            kind, pid, more = struct.unpack('>BHH', table[j:j + 5])
            pid &= 0x1fff
            if kind in (1, 2) and self.video is None:
                self.video = pid
                self.queues[pid] = Queue()
            elif kind in (6, 0x81) and self.audio is None:
                self.audio = pid
                self.queues[pid] = Queue()
            j += 5 + (more & 0xfff)

    def unit(self, pid):
        """One whole picture, or one piece of sound, has arrived."""
        data = ''.join(self.parts.pop(pid, ()))
        if len(data) < 14 or data[:3] != '\0\0\1' or not ord(data[7]) & 128:
            return
        pts = dts = read_time(data, 9)
        if ord(data[7]) & 64:
            dts = read_time(data, 14)
        size = struct.unpack('>H', data[4:6])[0]
        data = data[9 + ord(data[8]):size and size + 6 or None]
        queue = self.queues[pid]
        if pid == self.video:
            queue.add(dts - VIDEO_LEAD, pts, dts, self.bars.add(data))
            return
        starts = ac3_frames(data) or [0]
        for n, i in enumerate(starts):
            when = pts + n * AC3_TIME
            queue.add(when - AUDIO_LEAD, when, when,
                      data[i:(starts + [len(data)])[n + 1]])

    def drain(self, everything):
        out = []
        video = self.queues.get(self.video) or Queue()
        audio = self.queues.get(self.audio) or Queue()
        # Sound and picture go out in the order they are needed, so a full
        # pack of both has to be here before either can be sent.
        while video.size or audio.size:
            if not everything and video.size + audio.size < MAX_WAIT and (
                    video.size < PACK or
                    (self.audio is not None and audio.size < PACK)):
                break
            sound = not video.size or (
                audio.size and audio.units[0][0] <= video.units[0][0])
            self.write(out, sound, sound and audio or video)
        return ''.join(out)

    def write(self, out, sound, queue):
        """Write one pack, filled from one stream."""
        when = queue.units[0][0]
        if self.clock is None:
            self.clock = max(when, 0)
        self.clock = max(self.clock, when)
        system = self.packs % 40 == 0 and SYSTEM or ''
        room = PACK - 14 - len(system) - 9 - (sound and 4 or 0)
        # The time given is that of the first unit to start in this pack.
        head = ''
        flags = 0
        first = None
        left = len(queue.units[0][3]) - queue.position
        if queue.position == 0:
            first = queue.units[0]
        elif left <= room - 10 - (sound and 16 or 200) and len(queue.units) > 1:
            first = queue.units[1]
        if first:
            pts, dts = first[1:3]
            head = write_time(dts != pts and 3 or 2, pts)
            flags = 0x80
            if dts != pts:
                head += write_time(1, dts)
                flags = 0xc0
            room -= len(head)
        chunk, starts = queue.take(room, first is not None, sound)
        spare = room - len(chunk)
        padding = ''
        if spare > 200:
            padding = ('\0\0\1\xbe' + struct.pack('>H', spare - 6) +
                       '\xff' * (spare - 6))
        else:
            head += '\xff' * spare
        if sound:
            chunk = struct.pack('>BBH', 0x80, len(starts),
                                starts and starts[0] + 1 or 0) + chunk
        out.append(self.pack_header())
        out.append(system)
        out.append('\0\0\1' + (sound and '\xbd' or '\xe0') +
                   struct.pack('>HBBB', 3 + len(head) + len(chunk),
                               0x80, flags, len(head)))
        out.append(head)
        out.append(chunk)
        out.append(padding)
        self.packs += 1
        self.clock += PACK * 8 * 90000. / MUX_RATE

    def pack_header(self):
        ticks = int(self.clock * 300)
        base, extra = divmod(ticks, 300)
        base &= (1 << 33) - 1
        bits = (1 << 46 | (base >> 30) << 43 | 1 << 42 |
                (base >> 15 & 0x7fff) << 27 | 1 << 26 |
                (base & 0x7fff) << 11 | 1 << 10 | extra << 1 | 1)
        rate = (MUX_RATE / 400) << 2 | 3
        return ('\0\0\1\xba' + struct.pack('>Q', bits)[2:] +
                struct.pack('>I', rate)[1:] + '\xf8')


def _system_header():
    rate = MUX_RATE / 400
    return ('\0\0\1\xbb' + struct.pack('>H', 12) +
            struct.pack('>I', 1 << 23 | rate << 1 | 1)[1:] +
            '\x04\x21\xff' +
            '\xe0' + struct.pack('>H', 0xe000 | 1865) +
            '\xbd' + struct.pack('>H', 0xc000 | 32))

SYSTEM = _system_header()
