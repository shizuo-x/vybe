"""Minimal streaming ZIP writer.

`zipfile` cannot write to a non-seekable stream unless the archive is small
enough to buffer, which is exactly what we must avoid for a 500-track playlist.
This writer knows each file's size and CRC before writing, so it emits correct
local headers and needs no data descriptors and no seeking.
"""

import os
import struct
import time
import zlib


_LOCAL = struct.Struct("<IHHHHHIIIHH")
_CENTRAL = struct.Struct("<IHHHHHHIIIHHHHHII")
_EOCD = struct.Struct("<IHHHHIIH")


def _dos_datetime(ts):
    t = time.localtime(ts)
    year = max(1980, min(t.tm_year, 2107))
    date = ((year - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday
    clock = (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2)
    return date, clock


def _crc_and_size(path, chunk=1 << 20):
    crc = 0
    size = 0
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            crc = zlib.crc32(block, crc)
            size += len(block)
    return crc & 0xFFFFFFFF, size


class ZipStream:
    """Write a stored (uncompressed) zip incrementally.

    Audio is already compressed, so stored is both the fastest and the smallest
    sensible choice -- deflating an mp3 wastes CPU for no gain.
    """

    def __init__(self):
        self.central = []
        self.offset = 0

    def add_file(self, path, arcname):
        arcname = arcname.replace(os.sep, "/")
        raw_name = arcname.encode("utf-8")
        crc, size = _crc_and_size(path)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
        date, clock = _dos_datetime(mtime)

        # The central directory needs the offset of this file's LOCAL header,
        # not of its data. Capture it before anything is emitted.
        header_offset = self.offset

        header = _LOCAL.pack(
            0x04034B50,      # local file header signature
            20,              # version needed
            0x0800,          # flags: UTF-8 filenames
            0,               # method: stored
            clock, date,
            crc,
            size, size,
            len(raw_name),
            0,               # extra length
        )
        out = header + raw_name
        self.offset += len(out)
        yield out

        with open(path, "rb") as fh:
            while True:
                block = fh.read(1 << 20)
                if not block:
                    break
                self.offset += len(block)
                yield block

        self.central.append((
            raw_name, crc, size, header_offset, clock, date,
        ))

    def close(self):
        """Emit the central directory and end-of-central-directory record."""
        cd_start = self.offset
        for raw_name, crc, size, local_offset, clock, date in self.central:
            record = _CENTRAL.pack(
                0x02014B50,   # central directory signature
                20, 20,       # version made by / needed
                0x0800,       # flags: UTF-8
                0,            # method: stored
                clock, date,
                crc,
                size, size,
                len(raw_name),
                0, 0, 0, 0,   # extra, comment, disk, internal attrs
                0,            # external attrs
                local_offset,
            )
            self.offset += len(record) + len(raw_name)
            yield record + raw_name

        cd_size = self.offset - cd_start
        eocd = _EOCD.pack(
            0x06054B50,
            0, 0,
            len(self.central), len(self.central),
            cd_size,
            cd_start,
            0,
        )
        yield eocd
