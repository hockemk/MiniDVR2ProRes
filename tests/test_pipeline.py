"""
Regression tests for MiniDVR2ProRes. They need ffmpeg (on PATH or next to src/mdvr2prores.py).

    python -m unittest discover -s tests -v

A synthetic "Mini DVR" AVI is generated on the fly: one 704x240 MJPEG field per frame, sampled at
alternating times like a camera does, with the AVI header rate patched to the wrong ~15.4 fps value that
real captures carry.  The tests guard against the bugs found with real files:
  * timestamps rounded to the coarse AVI timebase (fields duplicated),
  * wrong field order flags in the .mov,
  * wrong top/bottom assignment.
"""
import os, struct, subprocess, sys, tempfile, unittest, zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import mdvr2prores as m

FF = m.find_ffmpeg()
SLOT_US = 64891            # what the real captures carry in the AVI header (scale/rate = 64891/1000000)


def make_raw_avi(path, seconds=3, first_is_top=True, static=False):
    """Fields are sampled at alternating times from a 59.94p source, like a camera does.
    first_is_top=True : even slots are TOP fields    (a tff recording)
    first_is_top=False: even slots are BOTTOM fields (a bff recording)
    static=True       : one still, softened picture. Top/bottom is then the ONLY difference between
                        consecutive fields, which is what the field-order detector needs (a moving test
                        pattern would add its own vertical motion). static=False: moving test pattern.
    The source is flagged top-field-first so separatefields yields T0,B0,T1,B1,... in that order."""
    keep = "eq(mod(n\\,4)\\,0)+eq(mod(n\\,4)\\,3)" if first_is_top else "eq(mod(n\\,4)\\,1)+eq(mod(n\\,4)\\,2)"
    pre = "select=eq(n\\,0),loop=loop=-1:size=1,gblur=sigma=1.5," if static else ""
    vf = f"{pre}setfield=tff,separatefields,select='{keep}',setpts=N/(60000/1001)/TB"
    subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=704x480:rate=60000/1001,format=yuv422p",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=31000",
                    "-t", str(seconds), "-vf", vf, "-r", "60000/1001", "-c:v", "mjpeg", "-q:v", "2",
                    "-pix_fmt", "yuvj420p", "-c:a", "pcm_s16le", "-ac", "1", "-shortest", str(path)], check=True)
    patch_header_rate(path)


def patch_header_rate(path):
    """Overwrite the video stream's scale/rate so one frame slot = 64.891 ms, as in real files."""
    data = bytearray(Path(path).read_bytes())
    i = data.find(b"strh")
    while i >= 0:
        if data[i + 8:i + 12] == b"vids":
            struct.pack_into("<II", data, i + 8 + 20, SLOT_US, 1000000)
            break
        i = data.find(b"strh", i + 4)
    Path(path).write_bytes(bytes(data))


def framemd5s(src, vf):
    r = subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-i", str(src), "-an", "-vf", vf,
                        "-f", "framemd5", "-"], capture_output=True, text=True, check=True)
    return [l.split(",")[-1].strip() for l in r.stdout.splitlines() if l and not l.startswith("#")]


def probe(path, entries, stream="v:0"):
    """ffprobe stream fields as a dict (ffprobe prints them in its own order)."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", f"stream={entries}",
                        "-of", "default=nw=1", str(path)], capture_output=True, text=True)
    return dict(l.split("=", 1) for l in r.stdout.split() if "=" in l)


@unittest.skipUnless(FF, "ffmpeg not found")
class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.tff = cls.dir / "TFF.AVI"            # still picture, even slots = top fields
        cls.bff = cls.dir / "BFF.AVI"            # still picture, even slots = bottom fields
        cls.moving = cls.dir / "MOVING.AVI"      # moving pattern
        make_raw_avi(cls.tff, static=True)
        make_raw_avi(cls.bff, first_is_top=False, static=True)
        make_raw_avi(cls.moving)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def opts(self, **kw):
        o = dict(preset="mp4", field="auto", fix_rate=True, profile=3, audio=True, proxy=False,
                 out_dir=str(self.dir), trim=4, crf=23)
        o.update(kw)
        return o

    def test_header_slot_is_read(self):
        self.assertAlmostEqual(m.avi_slot_us(self.tff), SLOT_US, delta=1)

    def test_no_duplicated_fields(self):
        """The coarse-timebase bug made ~75% of the fields exact duplicates."""
        vf = ",".join(m.timing_filters(m.avi_slot_us(self.moving)) + ["scale=out_range=pc", "format=gray"])
        md5 = framemd5s(self.moving, vf)
        dups = sum(1 for a, b in zip(md5, md5[1:]) if a == b)
        self.assertGreater(len(md5), 150)
        self.assertLessEqual(dups, 3, f"{dups} duplicated fields out of {len(md5)}")

    def test_field_order_detection(self):
        self.assertEqual(m.detect_field_order(FF, self.tff, m.avi_slot_us(self.tff))[0], "tff")
        self.assertEqual(m.detect_field_order(FF, self.bff, m.avi_slot_us(self.bff))[0], "bff")

    def test_mp4_is_960x720_59_94p_square_pixels(self):
        logs = []
        ok = m.convert_one(FF, self.tff, self.opts(), on_result=lambda *a: logs.append(a))
        self.assertTrue(ok)
        out = m.mp4_name(self.tff, self.dir)
        info = probe(out, "codec_name,width,height,r_frame_rate,sample_aspect_ratio")
        self.assertEqual((info["codec_name"], info["width"], info["height"], info["r_frame_rate"],
                          info["sample_aspect_ratio"]), ("h264", "960", "720", "60000/1001", "1:1"))
        self.assertEqual([a[2] for a in logs if a[0] == "MP4"], ["waiting", "working", "ok"])

    def test_archive_flags_are_consistent(self):
        # 'fiel' detail has two spellings for the same field order: older ffmpeg wrote
        # 1 (tff) / 6 (bff), newer ffmpeg (seen in 9.1) writes 9 / 14. Both pairs say
        # "top field first" / "bottom field first", so accept either.
        for src, want_details, want_mode in ((self.tff, (1, 9), 1), (self.bff, (6, 14), 2)):
            ok = m.convert_one(FF, src, self.opts(preset="archive"))
            self.assertTrue(ok)
            data = m.out_name(src, "archive", self.dir).read_bytes()
            fiel = data.find(b"fiel")
            self.assertIn(data[fiel + 5], want_details, "container field-order flag")
            hdr = data[data.find(b"icpf") + 4:]
            self.assertEqual((hdr[12] >> 2) & 3, want_mode, "ProRes bitstream interlace mode")

    def test_trim_keeps_4_3(self):
        for trim in (0, 4, 8):
            v, h = m.trim_px(trim)
            w, hh = 704 - 2 * h, 480 - 2 * v
            self.assertAlmostEqual(w / hh, 704 / 480, delta=0.003, msg=f"trim={trim}: {w}x{hh}")

    def test_trim_changes_archive_size(self):
        m.convert_one(FF, self.tff, self.opts(preset="archive", trim=4))
        info = probe(m.out_name(self.tff, "archive", self.dir), "width,height")
        self.assertEqual((info["width"], info["height"]), ("692", "472"))

    def test_destripe_filter_in_pipeline(self):
        self.assertIn("fftfilt", m.build_vf("mp4", destripe=1.0))
        self.assertIn("maskedmerge", m.build_vf("mp4", destripe=1.0))  # edge protection
        self.assertNotIn("fftfilt", m.build_vf("mp4", destripe=0.0))
        self.assertIsNone(m.destripe_filter(0.0))

    def test_destripe_removes_synthetic_stripes(self):
        """A flat field with the measured stripe pattern added must come back flat.
        Amplitudes are realistic (6 + 3 levels, like the samples): much larger
        stripes would trip the edge mask that protects real contours."""
        src = self.dir / "STRIPED.AVI"
        # luma = 128 + diagonal interference (fx=0.0948, fy=0.22) + subcarrier (fx=0.2656)
        lum = ("128+6*sin(2*PI*(0.0948*X+0.22*Y))+3*sin(2*PI*0.2656*X)")
        subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "color=size=704x240:rate=60000/1001",
                        "-vf", f"geq=lum='{lum}':cb=128:cr=128,format=yuvj420p",
                        "-t", "1", "-c:v", "mjpeg", "-q:v", "2", str(src)], check=True)

        def luma_std(vf):
            r = subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-i", str(src), "-an",
                                "-vf", vf + ",format=gray", "-f", "rawvideo", "-"],
                               capture_output=True, check=True)
            data = r.stdout
            mean = sum(data) / len(data)
            return (sum((b - mean) ** 2 for b in data) / len(data)) ** 0.5

        before = luma_std("null")
        after = luma_std(m.destripe_filter(1.0))
        self.assertGreater(before, 3)
        self.assertLess(after, before * 0.35, f"stripe std {before:.1f} -> {after:.1f}")

    def test_destripe_does_not_ring_at_edges(self):
        """Regression: the original single long notch (sigma_y=0.25) cut into
        fy=0, where vertical-edge energy lives, so contours rippled
        horizontally (max 4.4 levels on a 60->190 step). The five narrow
        notches must keep the ripple near the edge small."""
        r = subprocess.run([FF, "-hide_banner", "-loglevel", "error",
                            "-f", "lavfi", "-i", "color=size=704x240:rate=60000/1001",
                            "-vf", "geq=lum='if(lt(X,352),60,190)':cb=128:cr=128,"
                                   "format=yuvj420p," + m.destripe_filter(1.0) + ",format=gray",
                            "-frames:v", "1", "-f", "rawvideo", "-"],
                           capture_output=True, check=True)
        row = r.stdout[120 * 704:121 * 704]
        lo, hi = row[300], row[400]     # plateau levels (geq range scaling aside)
        ripple = max(abs(row[x] - lo) for x in range(352 - 60, 352 - 3))
        ripple = max(ripple, max(abs(row[x] - hi) for x in range(352 + 3, 352 + 60)))
        self.assertLessEqual(ripple, 2, f"edge ripple {ripple} levels")

    def test_installer_finds_program_in_both_layouts_and_fails_loudly(self):
        """Regression: a repository-layout package (installer/ + src/) made the
        installer silently skip mdvr2prores.py and report success while the old
        version stayed installed. It must look in ..\\src too, exit with an
        error when the program is missing, and verify the copy by hash."""
        ps1 = (Path(__file__).resolve().parent.parent / "installer" / "install.ps1").read_text(encoding="utf-8-sig")
        self.assertIn(r"..\src\mdvr2prores.py", ps1)
        self.assertIn("mdvr2prores.py was not found", ps1)
        self.assertIn("Get-FileHash", ps1)

    def test_release_zip_is_flat_like_v1_0(self):
        """The distributable ZIP must be the flat layout install.ps1 expects
        (install.bat and mdvr2prores.py side by side), with the installer's
        version stamped to match the program."""
        root = Path(__file__).resolve().parent.parent
        subprocess.run([sys.executable, str(root / "tools" / "make_release.py")],
                       check=True, capture_output=True, text=True)
        short = m.__version__
        zpath = root / "dist" / f"MiniDVR2ProRes_V{short}.zip"
        with zipfile.ZipFile(zpath) as z:
            names = z.namelist()
            self.assertEqual(sorted(names), sorted(
                f"MiniDVR2ProRes_V{short}/{f}" for f in
                ("install.bat", "install.ps1", "uninstall.bat", "uninstall.ps1",
                 "README.txt", "mdvr2prores.py")))
            ps1 = z.read(f"MiniDVR2ProRes_V{short}/install.ps1").decode("utf-8-sig")
            readme = z.read(f"MiniDVR2ProRes_V{short}/README.txt").decode("utf-8-sig")
            self.assertIn(f"V{m.__version__}", readme)
            self.assertIn("斜め縞", readme)
            prog = z.read(f"MiniDVR2ProRes_V{short}/mdvr2prores.py").decode("utf-8")
        self.assertIn(f"$Version = '{m.__version__}'", ps1)
        self.assertIn(f'__version__ = "{m.__version__}"', prog)

    def test_planned_outputs(self):
        self.assertEqual([k for k, _ in m.planned_outputs("a.AVI", dict(preset="mp4", proxy=True))], ["MP4"])
        self.assertEqual([k for k, _ in m.planned_outputs("a.AVI", dict(preset="archive", proxy=True))], ["ProRes", "MP4"])
        self.assertEqual([k for k, _ in m.planned_outputs("a.AVI", dict(preset="archive", proxy=False))], ["ProRes"])

    def test_avi_stalls_detects_video_stall(self):
        """idx1 interleave: audio chunks arriving with no fields between them = video stall."""
        def chunk(cid, size):
            return cid + struct.pack("<III", 0, 0, size)
        entries, v = [], 0
        for k in range(6):                       # normal: 32 fields per 0.528 s audio chunk
            entries += [chunk(b"00dc", 1000)] * 32 + [chunk(b"01wb", 32760)]
        entries += [chunk(b"01wb", 32760)] * 6   # stall: ~3.17 s of audio, no fields
        for k in range(4):
            entries += [chunk(b"00dc", 1000)] * 32 + [chunk(b"01wb", 32760)]
        strf = b"strf" + struct.pack("<I", 18) + struct.pack("<HHIIHH", 1, 1, 31000, 62000, 2, 16) + b"\0\0"
        idx = b"idx1" + struct.pack("<I", 16 * len(entries)) + b"".join(entries)
        src = self.dir / "STALL.AVI"
        src.write_bytes(b"auds" + strf + idx)
        stalls = m.avi_stalls(src)
        self.assertEqual(len(stalls), 1)
        after, n = stalls[0]
        self.assertEqual(after, 192)
        self.assertTrue(180 <= n <= 196 and n % 2 == 0, stalls)   # ~3.17 s, parity kept
        self.assertIn("if(gte(PTS/", m.timing_filters(94584.0, stalls)[1])

    def test_avi_stalls_none_without_idx1(self):
        src = self.dir / "NOIDX.AVI"
        src.write_bytes(b"RIFF....AVI ")
        self.assertEqual(m.avi_stalls(src), [])

    def _stall_avi(self, name, pattern):
        """Minimal AVI whose idx1 follows `pattern`: list of (fields, audio_chunks) groups,
        each audio chunk 32760 bytes = 0.528 s at the 62 kB/s the real captures use."""
        def chunk(cid, size):
            return cid + struct.pack("<III", 0, 0, size)
        entries = []
        for fields, audios in pattern:
            entries += [chunk(b"00dc", 1000)] * fields + [chunk(b"01wb", 32760)] * audios
        strf = b"strf" + struct.pack("<I", 18) + struct.pack("<HHIIHH", 1, 1, 31000, 62000, 2, 16) + b"\0\0"
        idx = b"idx1" + struct.pack("<I", 16 * len(entries)) + b"".join(entries)
        src = self.dir / name
        src.write_bytes(b"auds" + strf + idx)
        return src

    def test_avi_stalls_detects_short_stall(self):
        """A ~0.3 s stall is audible lip-sync error and must be repaired too (was ignored)."""
        # normal chunk, then a chunk with only 14 fields (0.30 s of audio unaccounted), then normal
        src = self._stall_avi("SHORTSTALL.AVI", [(32, 1), (14, 1), (32, 1), (32, 1)])
        stalls = m.avi_stalls(src)
        self.assertEqual(len(stalls), 1, stalls)
        after, n = stalls[0]
        self.assertEqual(after, 46)
        self.assertTrue(12 <= n <= 22 and n % 2 == 0, stalls)

    def test_avi_stalls_ignores_trailing_audio(self):
        """Audio chunks after the last field are the normal tail, not a stall to repair."""
        src = self._stall_avi("TRAILING.AVI", [(32, 1), (32, 1), (0, 3)])
        self.assertEqual(m.avi_stalls(src), [])

    def test_avi_stalls_walks_riff_without_reading_movie_data(self):
        """Long captures are multi-GB: idx1 must be found by seeking over the movi chunk,
        not by reading the whole file into memory."""
        def chunk(cid, size):
            return cid + struct.pack("<III", 0, 0, size)
        entries = [chunk(b"00dc", 1000)] * 32 + [chunk(b"01wb", 32760)] * 7 + [chunk(b"00dc", 1000)] * 32
        strf = b"strf" + struct.pack("<I", 18) + struct.pack("<HHIIHH", 1, 1, 31000, 62000, 2, 16) + b"\0\0"
        hdrl_body = b"hdrl" + b"auds" + strf
        hdrl = b"LIST" + struct.pack("<I", len(hdrl_body)) + hdrl_body
        movi_size = 200 * 1024 * 1024                      # sparse: not actually written
        idx = b"idx1" + struct.pack("<I", 16 * len(entries)) + b"".join(entries)
        src = self.dir / "BIG.AVI"
        with open(src, "wb") as f:
            f.write(b"RIFF" + struct.pack("<I", 0) + b"AVI " + hdrl)
            f.write(b"LIST" + struct.pack("<I", movi_size) + b"movi")
            f.seek(12 + len(hdrl) + 8 + movi_size)
            f.write(idx)
        stalls = m.avi_stalls(src)
        self.assertEqual(len(stalls), 1, stalls)
        self.assertEqual(stalls[0][0], 32)


if __name__ == "__main__":
    unittest.main()
