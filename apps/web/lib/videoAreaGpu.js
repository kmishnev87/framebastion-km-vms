import { snapVideoTarget, VIDEO_SCALE_MAX_TAPS } from "./videoAreaScale";

const vertex = `#version 300 es
void main() {
  vec2 corner = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2));
  gl_Position = vec4(corner * 2.0 - 1.0, 0.0, 1.0);
}`;

// Average the area covered by an output sample, including fractional coverage
// at both ends. Fully covered pixels have weight 1. A footprint of 1 gives
// ordinary linear interpolation. Two separable passes have the same weights
// as the rectangle in one pass, without a loop over its full area.
const fragment = `#version 300 es
precision highp float;
precision highp int;
uniform sampler2D frame;
uniform bool vertical;
uniform ivec2 origin;
uniform int outputLength;
uniform float footprint;
out vec4 color;
void main() {
  ivec2 p = ivec2(gl_FragCoord.xy) - origin;
  ivec2 source = textureSize(frame, 0);
  int length = vertical ? source.y : source.x;
  int i = vertical ? outputLength - 1 - p.y : p.x;
  float center = (float(i) + 0.5) * float(length) / float(outputLength);
  float lo = center - footprint * 0.5;
  float hi = center + footprint * 0.5;
  int begin = int(floor(lo));
  vec3 sum = vec3(0.0);
  float covered = 0.0;
  for (int j = 0; j < ${VIDEO_SCALE_MAX_TAPS}; ++j) {
    int offset = begin + j;
    float cell = float(offset);
    if (cell >= hi) break;
    float weight = max(0.0, min(hi, cell + 1.0) - max(lo, cell));
    int at = clamp(offset, 0, length - 1);
    sum += weight * texelFetch(frame, vertical ? ivec2(p.x, at) : ivec2(at, p.y), 0).rgb;
    covered += weight;
  }
  color = vec4(sum / max(covered, 0.00001), 1.0);
}`;

function shader(gl, type, source) {
  const compiled = gl.createShader(type);
  gl.shaderSource(compiled, source);
  gl.compileShader(compiled);
  if (!gl.getShaderParameter(compiled, gl.COMPILE_STATUS)) {
    gl.deleteShader(compiled);
    throw new Error("area-shader");
  }
  return compiled;
}

export function createAreaVideoRenderer(canvas) {
  const gl = canvas.getContext("webgl2", { alpha: false, antialias: false, depth: false, stencil: false,
    powerPreference: "low-power", failIfMajorPerformanceCaveat: true });
  if (!gl) throw new Error("area-gpu-unavailable");
  const program = gl.createProgram();
  let vs, fs, feedback, intermediate, videoTexture, vao;
  const dispose = () => {
    if (vao) gl.deleteVertexArray(vao);
    if (videoTexture) gl.deleteTexture(videoTexture);
    if (intermediate) gl.deleteTexture(intermediate);
    if (feedback) gl.deleteFramebuffer(feedback);
    if (vs) gl.deleteShader(vs);
    if (fs) gl.deleteShader(fs);
    gl.deleteProgram(program);
  };
  try {
    vs = shader(gl, gl.VERTEX_SHADER, vertex);
    fs = shader(gl, gl.FRAGMENT_SHADER, fragment);
    gl.attachShader(program, vs);
    gl.attachShader(program, fs);
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error("area-link");
    feedback = gl.createFramebuffer();
    intermediate = gl.createTexture();
    videoTexture = gl.createTexture();
    vao = gl.createVertexArray();
    if (!feedback || !intermediate || !videoTexture || !vao) throw new Error("area-gpu-resources");
  } catch (error) {
    dispose();
    throw error;
  }

  const maxSize = gl.getParameter(gl.MAX_TEXTURE_SIZE);
  gl.useProgram(program);
  gl.bindVertexArray(vao);
  gl.activeTexture(gl.TEXTURE0);
  gl.uniform1i(gl.getUniformLocation(program, "frame"), 0);
  const uniform = Object.fromEntries(["vertical", "origin", "outputLength", "footprint"]
    .map((name) => [name, gl.getUniformLocation(program, name)]));
  for (const tex of [intermediate, videoTexture]) {
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  }
  gl.clearColor(0, 0, 0, 1);
  let inputSize = "", workSize = "";

  function draw(video, plan) {
    const { source, box, target } = plan;
    if (gl.isContextLost() || Math.max(source.width, source.height, box.width, box.height) > maxSize) {
      throw new Error("area-gpu-size");
    }
    // Resize and draw in the same task: the DOM surface is never published
    // with a cleared buffer in between. The video element remains attached.
    if (canvas.width !== box.width) canvas.width = box.width;
    if (canvas.height !== box.height) canvas.height = box.height;
    const input = `${source.width}x${source.height}`;
    gl.bindTexture(gl.TEXTURE_2D, videoTexture);
    if (input !== inputSize) {
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, video);
      if (gl.getError() !== gl.NO_ERROR) throw new Error("area-gpu-upload");
      inputSize = input;
    } else {
      gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, gl.RGBA, gl.UNSIGNED_BYTE, video);
    }
    const intermediateSize = `${target.width}x${source.height}`;
    gl.bindFramebuffer(gl.FRAMEBUFFER, feedback);
    if (intermediateSize !== workSize) {
      gl.bindTexture(gl.TEXTURE_2D, intermediate);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, target.width, source.height, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, intermediate, 0);
      if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) throw new Error("area-gpu-buffer");
      workSize = intermediateSize;
    }
    gl.bindTexture(gl.TEXTURE_2D, videoTexture);
    gl.viewport(0, 0, target.width, source.height);
    gl.uniform1i(uniform.vertical, 0);
    gl.uniform2i(uniform.origin, 0, 0);
    gl.uniform1i(uniform.outputLength, target.width);
    gl.uniform1f(uniform.footprint, plan.footprintX);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.bindTexture(gl.TEXTURE_2D, intermediate);
    gl.clear(gl.COLOR_BUFFER_BIT);
    const { x: left, y: top } = snapVideoTarget(plan);
    const bottom = box.height - target.height - top;
    gl.viewport(left, bottom, target.width, target.height);
    gl.uniform1i(uniform.vertical, 1);
    gl.uniform2i(uniform.origin, left, bottom);
    gl.uniform1i(uniform.outputLength, target.height);
    gl.uniform1f(uniform.footprint, plan.footprintY);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  }
  return { draw, dispose };
}
