"""Runs .rknn image encoders through librknnrt 2.x."""
import ctypes as C
import io

from PIL import Image, ImageOps

NCHW, NHWC, UINT8 = 0, 1, 3
QUERY_IO, QUERY_INPUT, QUERY_OUTPUT = 0, 1, 2
ALL_CORES = 7
MAX_PIXELS = 50_000_000


class ImageError(ValueError):
    pass


class IONum(C.Structure):
    _fields_ = [("n_input", C.c_uint32), ("n_output", C.c_uint32)]


class TensorAttr(C.Structure):
    _fields_ = [("index", C.c_uint32), ("n_dims", C.c_uint32), ("dims", C.c_uint32 * 16),
                ("name", C.c_char * 256), ("n_elems", C.c_uint32), ("size", C.c_uint32),
                ("fmt", C.c_int), ("type", C.c_int), ("qnt_type", C.c_int), ("fl", C.c_int8),
                ("zp", C.c_int32), ("scale", C.c_float), ("w_stride", C.c_uint32),
                ("size_with_stride", C.c_uint32), ("pass_through", C.c_uint8), ("h_stride", C.c_uint32)]


class Input(C.Structure):
    _fields_ = [("index", C.c_uint32), ("buf", C.c_void_p), ("size", C.c_uint32),
                ("pass_through", C.c_uint8), ("type", C.c_int), ("fmt", C.c_int)]


class Output(C.Structure):
    _fields_ = [("want_float", C.c_uint8), ("is_prealloc", C.c_uint8), ("index", C.c_uint32),
                ("buf", C.c_void_p), ("size", C.c_uint32)]


def prepare(data, width, height):
    """Decode an image, pad it to a square and resize it. Returns RGB bytes."""
    try:
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > MAX_PIXELS:
            raise ImageError(f"The image is too large; the limit is {MAX_PIXELS // 10**6} megapixels.")
        img.draft("RGB", (width * 2, height * 2))  # lets big JPEGs decode at a smaller size
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "P"):  # put transparent images on white
            img = img.convert("RGBA")
            img = Image.alpha_composite(Image.new("RGBA", img.size, "white"), img)
        img = img.convert("RGB")
    except ImageError:
        raise
    except Exception:  # Pillow raises many types for bad files
        raise ImageError("The image could not be read. Send a PNG, JPEG, WebP or GIF.") from None
    return ImageOps.pad(img, (width, height), Image.Resampling.BICUBIC, color=_edge_color(img)).tobytes()


def _edge_color(img):
    """Average color of the two edges that get padded. Models describe padding
    in any other color as a border that is part of the picture."""
    w, h = img.size
    edges = [(0, 0, w, 1), (0, h - 1, w, h)] if w > h else [(0, 0, 1, h), (w - 1, 0, w, h)]
    pixels = [img.crop(e).resize((1, 1), Image.Resampling.BOX).getpixel((0, 0)) for e in edges]
    return tuple(sum(c) // 2 for c in zip(*pixels))


class Encoder:
    def __init__(self, library, path):
        self.lib = C.CDLL(library)
        ctx, i, u32, ptr = C.c_uint64, C.c_int, C.c_uint32, C.c_void_p
        for name, args in {
            "rknn_init": [C.POINTER(ctx), ptr, u32, u32, ptr], "rknn_destroy": [ctx],
            "rknn_query": [ctx, i, ptr, u32], "rknn_set_core_mask": [ctx, i],
            "rknn_inputs_set": [ctx, u32, C.POINTER(Input)], "rknn_run": [ctx, ptr],
            "rknn_outputs_get": [ctx, u32, C.POINTER(Output), ptr],
            "rknn_outputs_release": [ctx, u32, C.POINTER(Output)],
        }.items():
            fn = getattr(self.lib, name)
            fn.argtypes, fn.restype = args, i
        self.ctx = ctx()
        self._check("load", self.lib.rknn_init(C.byref(self.ctx), C.c_char_p(str(path).encode()), 0, 0, None))
        try:
            self.lib.rknn_set_core_mask(self.ctx, ALL_CORES)
            io_num, inp, out = IONum(), TensorAttr(), TensorAttr()
            for what, attr in ((QUERY_IO, io_num), (QUERY_INPUT, inp), (QUERY_OUTPUT, out)):
                self._check("inspect", self.lib.rknn_query(self.ctx, what, C.byref(attr), C.sizeof(attr)))
            dims = list(inp.dims)
            self.height, self.width = dims[2:4] if inp.fmt == NCHW else dims[1:3]
            shape = [d for d in list(out.dims)[:out.n_dims] if d > 1]
            if len(shape) != 2 or io_num.n_input != 1:
                raise RuntimeError(f"unsupported image encoder: {io_num.n_input} inputs, output shape {shape}")
            self.tokens, self.embed_size = shape
            self.n_output = io_num.n_output
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _check(what, ret):
        if ret != 0:
            raise RuntimeError(f"could not {what} the image encoder (error {ret})")

    def close(self):
        if self.ctx:
            self.lib.rknn_destroy(self.ctx)
            self.ctx = C.c_uint64()

    def encode(self, data):
        """Return the image's embedding as raw float32 bytes."""
        rgb = prepare(data, self.width, self.height)
        inp = Input(buf=C.cast(C.c_char_p(rgb), C.c_void_p), size=len(rgb), type=UINT8, fmt=NHWC)
        self._check("feed", self.lib.rknn_inputs_set(self.ctx, 1, C.byref(inp)))
        self._check("run", self.lib.rknn_run(self.ctx, None))
        outs = (Output * self.n_output)(*[Output(want_float=1, index=i) for i in range(self.n_output)])
        self._check("read", self.lib.rknn_outputs_get(self.ctx, self.n_output, outs, None))
        try:
            row, size = self.embed_size * 4, self.tokens * self.embed_size * 4
            if any(o.size < size for o in outs):
                raise RuntimeError("the image encoder returned less data than expected")
            raw = [C.string_at(o.buf, size) for o in outs]
        finally:
            self.lib.rknn_outputs_release(self.ctx, self.n_output, outs)
        if len(raw) == 1:
            return raw[0]
        # Extra outputs (Qwen3-VL "deepstack") are interleaved token by token.
        return b"".join(r[t * row:(t + 1) * row] for t in range(self.tokens) for r in raw)
