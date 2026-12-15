import assert from 'node:assert/strict';
import test from 'node:test';
import { existsSync, readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { fileURLToPath } from 'node:url';
const root = new URL('../../../', import.meta.url);
registerHooks({ resolve(specifier, context, next) {
  const base = specifier.startsWith('@/') ? new URL(specifier.slice(2), root) : specifier.startsWith('.') ? new URL(specifier, context.parentURL) : null;
  if (base) for (const suffix of ['.ts', '/index.ts']) if (existsSync(fileURLToPath(base.href + suffix))) return { url: base.href + suffix, shortCircuit: true };
  return next(specifier, context);
} });
const M = await import('../../../lib/model3d/model-formats.ts');
const F = await import('../../../lib/documents/file-formats.ts');

const bytes = (text) => new TextEncoder().encode(text);

test('3D files open as a model preview, meshes through three.js and splats through Spark', () => {
  for (const path of ['a/robot.glb', 'scene.gltf', 'mesh.OBJ', 'part.stl', 'cloud.ply', 'rig.fbx', 'print.3mf', 'room.spz', 'x.splat', 'y.ksplat', 'z.sog']) {
    assert.equal(F.describeFileFormat(path).preview, 'model3d', path);
  }
  for (const ext of M.MODEL_EXTENSIONS) assert.equal(F.describeFileFormat(`m.${ext}`).preview, 'model3d', ext);
  assert.equal(M.modelLoader('glb'), 'gltf');
  assert.equal(M.modelLoader('SPZ'), 'splat');
  assert.equal(M.modelLoader('ply'), 'ply');
  assert.equal(M.modelLoader('blend'), null, 'a .blend file needs Blender to export it first');
  assert.equal(M.splatFormat('sog'), 'pcsogszip');
  assert.equal(M.splatFormat('ply'), 'ply');
  assert.equal(M.splatFormat('obj'), null);
});

test('a PLY is a Gaussian splat only when its vertices carry SH colour, scale and rotation', () => {
  const splat = 'ply\nformat binary_little_endian 1.0\nelement vertex 3\nproperty float x\nproperty float y\nproperty float z\nproperty float f_dc_0\nproperty float f_dc_1\nproperty float f_dc_2\nproperty float opacity\nproperty float scale_0\nproperty float rot_0\nend_header\n\u0000\u0001';
  const cloud = 'ply\nformat ascii 1.0\nelement vertex 2\nproperty float x\nproperty float y\nproperty float z\nproperty uchar red\nend_header\n0 0 0 255\n';
  const splatHeader = M.plyHeader(bytes(splat));
  assert.ok(splatHeader?.endsWith('end_header'));
  assert.equal(M.isGaussianPlyHeader(splatHeader), true);
  assert.equal(M.isGaussianPlyHeader(M.plyHeader(bytes(cloud))), false);
  assert.equal(M.plyHeader(bytes('solid cube\nfacet normal 0 0 1')), null, 'not a PLY file');
  assert.equal(M.plyHeader(bytes('ply\nformat ascii 1.0\n')), null, 'a header that never ends');
});

test('files a model names relatively resolve next to it and never above the project', () => {
  assert.equal(M.siblingPath('assets/car/car.gltf', 'car.bin'), 'assets/car/car.bin');
  assert.equal(M.siblingPath('assets/car/car.gltf', './textures/paint%20base.png'), 'assets/car/textures/paint base.png');
  assert.equal(M.siblingPath('assets/car/car.gltf', '../shared/env.hdr'), 'assets/shared/env.hdr');
  assert.equal(M.siblingPath('car.gltf', '../../etc/passwd'), null);
  assert.equal(M.siblingPath('car.gltf', 'https://example.com/x.bin'), null);
  assert.equal(M.siblingPath('car.gltf', 'data:application/octet-stream;base64,AA=='), null);
});

test('the file viewer hands 3D files to the model preview and the workbench sizes their cards', () => {
  const read = (path) => readFileSync(new URL(path, root), 'utf8');
  const viewer = read('components/files/file-viewer.tsx');
  assert.match(viewer, /format\.preview === "model3d"/);
  assert.match(viewer, /import\("\.\/preview\/model-preview"\)/, 'three.js loads only when a model is opened');
  assert.match(read('components/workbench/workbench-preview.tsx'), /format\.preview === "model3d"/);
  const preview = read('components/files/preview/model-preview.tsx');
  assert.match(preview, /await import\("@sparkjsdev\/spark"\)/, 'Spark loads only for splats');
  assert.match(preview, /forceContextLoss\(\)/, 'a closed model gives its WebGL context back');
  assert.match(preview, /IntersectionObserver/, 'an off-screen model stops drawing');
});
