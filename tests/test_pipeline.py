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
import os, struct, subprocess, sys, tempfile, unittest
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
        for src, want_detail, want_mode in ((self.tff, 1, 1), (self.bff, 6, 2)):
            ok = m.convert_one(FF, src, self.opts(preset="archive"))
            self.assertTrue(ok)
            data = m.out_name(src, "archive", self.dir).read_bytes()
            fiel = data.find(b"fiel")
            self.assertEqual(data[fiel + 5], want_detail, "container field-order flag")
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

    def test_planned_outputs(self):
        self.assertEqual([k for k, _ in m.planned_outputs("a.AVI", dict(preset="mp4", proxy=True))], ["MP4"])
        self.assertEqual([k for k, _ in m.planned_outputs("a.AVI", dict(preset="archive", proxy=True))], ["ProRes", "MP4"])
        self.assertEqual([k for k, _ in m.planned_outputs("a.AVI", dict(preset="archive", proxy=False))], ["ProRes"])


if __name__ == "__main__":
    unittest.main()
