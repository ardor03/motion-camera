"""OpenCL motion detection on a physical GPU."""
from functools import lru_cache
import math
import warnings

import numpy as np


SOURCE = r"""
float sample_luma(__global const uchar *image, int x, int y, int stride,
                  int source_width, int source_height, int width, int height)
{
    float sx = clamp((x + 0.5f) * source_width / width - 0.5f, 0.0f, (float)(source_width - 1));
    float sy = clamp((y + 0.5f) * source_height / height - 0.5f, 0.0f, (float)(source_height - 1));
    int x0 = (int)sx;
    int y0 = (int)sy;
    int x1 = min(x0 + 1, source_width - 1);
    int y1 = min(y0 + 1, source_height - 1);
    float top = mix((float)image[y0 * stride + x0], (float)image[y0 * stride + x1], sx - x0);
    float bottom = mix((float)image[y1 * stride + x0], (float)image[y1 * stride + x1], sx - x0);
    return mix(top, bottom, sy - y0);
}

__kernel void update(
    __global const uchar *image, __global float *background,
    __global float *variance, __global uchar *candidate,
    __global uchar *age, __global uchar *mask, int stride,
    int source_width, int source_height, int analysis_width, int analysis_height,
    int left, int top, int width, int size, int first, int warmup)
{
    int i = get_global_id(0);
    if (i >= size) return;
    uchar gray = convert_uchar_sat_rte(sample_luma(image, i % width + left, i / width + top, stride,
                                                   source_width, source_height,
                                                   analysis_width, analysis_height));
    if (first) {
        background[i] = gray;
        variance[i] = 36.0f;
        candidate[i] = gray;
        age[i] = 0;
        mask[i] = 0;
        return;
    }
    float difference = gray - background[i];
    float threshold = clamp(3.5f * sqrt(variance[i]), 16.0f, 40.0f);
    if (warmup || fabs(difference) <= threshold) {
        float rate = warmup ? 0.16f : 0.025f;
        background[i] += rate * difference;
        variance[i] = max(9.0f, variance[i] + rate * (difference * difference - variance[i]));
        age[i] = 0;
        mask[i] = 0;
    } else {
        if (age[i] && abs((int)gray - candidate[i]) <= 8) {
            age[i]++;
        } else {
            candidate[i] = gray;
            age[i] = 1;
        }
        mask[i] = 1;
        if (age[i] >= 24) {
            background[i] = gray;
            variance[i] = 36.0f;
            age[i] = 0;
            mask[i] = 0;
        }
    }
}

// Remove isolated pixels and send each group's total to the second reduction.
__kernel void filter_and_count(
    __global const uchar *mask, __global uint *counts,
    int width, int height, __local uint *sums)
{
    int i = get_global_id(0);
    int offset = get_local_id(0);
    uint keep = 0;
    if (i < width * height && mask[i]) {
        int x = i % width;
        int y = i / width;
        uint neighbors = 0;
        for (int dy = max(-1, -y); dy <= min(1, height - 1 - y); dy++) {
            for (int dx = max(-1, -x); dx <= min(1, width - 1 - x); dx++) {
                neighbors += mask[i + dy * width + dx];
            }
        }
        // A one-pixel-wide zone has at most three neighbors including itself.
        uint available = min(3, width) * min(3, height);
        keep = neighbors >= min(5u, available);
    }
    sums[offset] = keep;
    barrier(CLK_LOCAL_MEM_FENCE);
    for (int step = get_local_size(0) / 2; step; step /= 2) {
        if (offset < step) sums[offset] += sums[offset + step];
        barrier(CLK_LOCAL_MEM_FENCE);
    }
    if (!offset) counts[get_group_id(0)] = sums[0];
}

__kernel void decide(
    __global const uint *counts, __global uchar *moving,
    uint groups, float min_area, __local uint *sums)
{
    uint offset = get_local_id(0);
    uint total = 0;
    for (uint group = offset; group < groups; group += get_local_size(0))
        total += counts[group];
    sums[offset] = total;
    barrier(CLK_LOCAL_MEM_FENCE);
    for (int step = get_local_size(0) / 2; step; step /= 2) {
        if (offset < step) sums[offset] += sums[offset + step];
        barrier(CLK_LOCAL_MEM_FENCE);
    }
    if (!offset) moving[0] = sums[0] >= min_area;
}
"""


@lru_cache(maxsize=1)
def runtime():
    """Build the kernels up front so a requested GPU mode fails before capture."""
    import pyopencl as cl

    try:
        platforms = cl.get_platforms()
    except cl.Error as error:
        raise RuntimeError("No OpenCL platform is available.") from error
    gpus = []
    for platform in platforms:
        try:
            gpus.extend(device for device in platform.get_devices(device_type=cl.device_type.GPU)
                        if device.available and device.compiler_available)
        except cl.Error:
            continue
    if not gpus:
        raise RuntimeError("No OpenCL GPU with an available compiler")
    errors = []
    for device in gpus:
        try:
            context = cl.Context([device])
            cl.CommandQueue(context)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", cl.CompilerWarning)
                program = cl.Program(context, SOURCE).build()
            return cl, context, program, device
        except cl.Error as error:
            errors.append(error)
    raise RuntimeError("Could not initialize OpenCL on an available GPU") from errors[-1]


class OpenCLMotion:
    def __init__(self, zone, min_area):
        self.cl, self.context, program, device = runtime()
        self.device_name = device.name.strip()
        self.queue = self.cl.CommandQueue(self.context)
        self.update = self.cl.Kernel(program, "update")
        self.filter_and_count = self.cl.Kernel(program, "filter_and_count")
        self.decide = self.cl.Kernel(program, "decide")
        group_limit = min(kernel.get_work_group_info(self.cl.kernel_work_group_info.WORK_GROUP_SIZE, device)
                          for kernel in (self.update, self.filter_and_count, self.decide))
        group_limit = min(128, group_limit, device.max_work_item_sizes[0])
        self.group_size = 1 << (group_limit.bit_length() - 1)
        self.zone = zone
        self.min_area = np.float32(min_area)
        self.frame_shape = None
        self.source_shape = None
        self.image_bytes = 0
        self.result = np.empty(1, dtype=np.uint8)

    def allocate(self, shape):
        height, width = shape
        x0, y0, x1, y1 = self.zone
        self.left, self.top = int(x0 * width), int(y0 * height)
        self.width = math.ceil(x1 * width) - self.left
        self.height = math.ceil(y1 * height) - self.top
        self.size = self.width * self.height
        self.groups = (self.size + self.group_size - 1) // self.group_size
        self.global_size = (self.groups * self.group_size,)
        self.local_size = (self.group_size,)
        flags = self.cl.mem_flags
        self.background = self.cl.Buffer(self.context, flags.READ_WRITE, 4 * self.size)
        self.variance = self.cl.Buffer(self.context, flags.READ_WRITE, 4 * self.size)
        self.candidate = self.cl.Buffer(self.context, flags.READ_WRITE, self.size)
        self.age = self.cl.Buffer(self.context, flags.READ_WRITE, self.size)
        self.mask = self.cl.Buffer(self.context, flags.READ_WRITE, self.size)
        self.counts = self.cl.Buffer(self.context, flags.READ_WRITE, 4 * self.groups)
        self.moving = self.cl.Buffer(self.context, flags.WRITE_ONLY, self.result.nbytes)
        self.shared = self.cl.LocalMemory(4 * self.group_size)
        self.frame_shape = shape

    def apply(self, plane, source_width, source_height, width, height, warmup=False):
        pixels = np.frombuffer(plane, dtype=np.uint8)
        first = (source_height, source_width) != self.source_shape or (height, width) != self.frame_shape
        if first:
            self.allocate((height, width))
            self.source_shape = (source_height, source_width)
        if pixels.nbytes != self.image_bytes:
            self.image_bytes = pixels.nbytes
            self.image = self.cl.Buffer(self.context, self.cl.mem_flags.READ_ONLY, self.image_bytes)
        self.cl.enqueue_copy(self.queue, self.image, pixels)
        self.update(self.queue, self.global_size, self.local_size,
                    self.image, self.background, self.variance, self.candidate, self.age, self.mask,
                    np.int32(plane.line_size), np.int32(source_width), np.int32(source_height),
                    np.int32(width), np.int32(height), np.int32(self.left), np.int32(self.top),
                    np.int32(self.width), np.int32(self.size), np.int32(first), np.int32(warmup))
        if first or warmup:
            return False
        self.filter_and_count(self.queue, self.global_size, self.local_size, self.mask, self.counts,
                              np.int32(self.width), np.int32(self.height), self.shared)
        self.decide(self.queue, self.local_size, self.local_size, self.counts, self.moving,
                    np.uint32(self.groups), self.min_area, self.shared)
        self.cl.enqueue_copy(self.queue, self.result, self.moving)
        return bool(self.result[0])
