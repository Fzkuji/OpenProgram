"use client";
import { useEffect, useRef, useState } from "react";
import * as THREE from "three";
import { fileName } from "@/lib/files/prose-file-paths";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";
import { useTranslation } from "@/lib/i18n";
import { countText } from "@/lib/i18n/format";
import { fileExtension } from "@/lib/documents/file-formats";
import type { SplatFileType } from "@sparkjsdev/spark";
import { isGaussianPlyHeader, modelLoader, plyHeader, splatFormat } from "@/lib/model3d/model-formats";
import styles from "./preview.module.css";
import { Box, Download, FlipVertical2, Focus } from "lucide-react";
import { PreviewToolbar, ToolbarButton, ToolbarSeparator, ToolbarSpacer } from "./toolbar/preview-toolbar";

/** One 3D file in a WebGL canvas: meshes and point clouds through
 *  three.js loaders, Gaussian splats (3DGS) through Spark. Drag orbits,
 *  right-drag pans, the wheel zooms. The loop runs only while the canvas
 *  is on screen, so a board full of models costs nothing off-screen. */

interface Loaded {
  object: THREE.Object3D;
  box: THREE.Box3;
  kind: "mesh" | "points" | "splat";
  count: number;
}

type Status = { phase: "loading" } | { phase: "ready"; kind: Loaded["kind"]; count: number } | { phase: "failed"; message: string };

export function ModelPreview({ sourceUrl, path, resolveSibling, hideDownload = false }: {
  sourceUrl: string;
  path: string;
  /** A URL for a file the model names relatively (a glTF's .bin and
   *  textures), or null when it cannot be reached. */
  resolveSibling?: (relative: string) => string | null;
  hideDownload?: boolean;
}) {
  const { text } = useTranslation();
  const host = useRef<HTMLDivElement | null>(null);
  const actions = useRef<{ reset(): void; flip(on: boolean): void; wire(on: boolean): void } | null>(null);
  const resolver = useRef(resolveSibling);
  const [status, setStatus] = useState<Status>({ phase: "loading" });
  const [flipped, setFlipped] = useState(false);
  const [wire, setWire] = useState(false);
  useEffect(() => { resolver.current = resolveSibling; });

  useEffect(() => {
    const element = host.current;
    if (!element) return;
    let alive = true;
    const abort = new AbortController();
    const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, preserveDrawingBuffer: false });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 0.9;
    renderer.domElement.style.display = "block";
    renderer.domElement.style.width = "100%";
    renderer.domElement.style.height = "100%";
    renderer.domElement.style.touchAction = "none";
    element.appendChild(renderer.domElement);
    const scene = new THREE.Scene();
    const pmrem = new THREE.PMREMGenerator(renderer);
    const environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
    scene.environment = environment;
    scene.add(new THREE.HemisphereLight(0xffffff, 0x333333, 0.35));
    const sun = new THREE.DirectionalLight(0xffffff, 0.9);
    sun.position.set(3, 5, 4);
    scene.add(sun);
    const camera = new THREE.PerspectiveCamera(45, 1, 0.01, 1000);
    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.12;
    const pivot = new THREE.Group();
    scene.add(pivot);
    let dirty = true;
    let continuous = false;
    let home: { position: THREE.Vector3; target: THREE.Vector3 } | null = null;
    const disposers: (() => void)[] = [];
    controls.addEventListener("change", () => { dirty = true; });

    const size = () => {
      const { width, height } = element.getBoundingClientRect();
      if (width < 1 || height < 1) return;
      renderer.setSize(width, height, false);
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
      dirty = true;
    };
    size();
    const resize = new ResizeObserver(size);
    resize.observe(element);
    const frame = () => {
      controls.update();
      if (!dirty && !continuous) return;
      dirty = false;
      renderer.render(scene, camera);
    };
    const visible = new IntersectionObserver(([entry]) => {
      renderer.setAnimationLoop(entry?.isIntersecting ? frame : null);
    });
    visible.observe(element);

    const fit = (box: THREE.Box3) => {
      const center = box.getCenter(new THREE.Vector3());
      const radius = Math.max(box.getSize(new THREE.Vector3()).length() / 2, 1e-3);
      const distance = radius / Math.sin(THREE.MathUtils.degToRad(camera.fov / 2)) * 1.05;
      camera.near = radius / 200;
      camera.far = radius * 200;
      camera.updateProjectionMatrix();
      const direction = new THREE.Vector3(1, 0.65, 1.15).normalize();
      home = { position: center.clone().addScaledVector(direction, distance), target: center.clone() };
      camera.position.copy(home.position);
      controls.target.copy(home.target);
      controls.update();
      dirty = true;
    };

    actions.current = {
      reset() { if (home) { camera.position.copy(home.position); controls.target.copy(home.target); controls.update(); dirty = true; } },
      flip(on) { pivot.rotation.x = on ? Math.PI : 0; dirty = true; },
      wire(on) {
        pivot.traverse((node) => {
          const material = (node as THREE.Mesh).material;
          for (const one of Array.isArray(material) ? material : material ? [material] : []) {
            if ("wireframe" in one) (one as THREE.MeshStandardMaterial).wireframe = on;
          }
        });
        dirty = true;
      },
    };

    void (async () => {
      try {
        const response = await fetch(sourceUrl, { signal: abort.signal, credentials: "same-origin" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const buffer = await response.arrayBuffer();
        if (!alive) return;
        const loaded = await loadModel(buffer, path, (relative) => resolver.current?.(relative) ?? null, renderer, scene, disposers);
        if (!alive) { loaded.object.removeFromParent(); return; }
        // The pivot sits at the model's centre, so flipping turns it in place.
        const center = loaded.box.getCenter(new THREE.Vector3());
        loaded.object.position.sub(center);
        pivot.add(loaded.object);
        const box = loaded.box.clone().translate(center.clone().negate());
        continuous = loaded.kind === "splat";
        fit(box);
        if (loaded.kind === "points") {
          const radius = box.getSize(new THREE.Vector3()).length();
          ((loaded.object as THREE.Points).material as THREE.PointsMaterial).size = radius / 400;
        }
        setStatus({ phase: "ready", kind: loaded.kind, count: loaded.count });
      } catch (failure) {
        if (!alive) return;
        setStatus({ phase: "failed", message: failure instanceof Error ? failure.message : String(failure) });
      }
    })();

    return () => {
      alive = false;
      abort.abort();
      actions.current = null;
      renderer.setAnimationLoop(null);
      visible.disconnect();
      resize.disconnect();
      controls.dispose();
      for (const dispose of disposers) dispose();
      scene.traverse((node) => {
        const mesh = node as THREE.Mesh;
        mesh.geometry?.dispose();
        const material = mesh.material;
        for (const one of Array.isArray(material) ? material : material ? [material] : []) {
          for (const value of Object.values(one)) if (value instanceof THREE.Texture) value.dispose();
          one.dispose();
        }
      });
      environment.dispose();
      pmrem.dispose();
      renderer.dispose();
      renderer.forceContextLoss();
      renderer.domElement.remove();
    };
  }, [sourceUrl, path]);

  const name = fileName(path);
  const ext = fileExtension(path).toUpperCase();
  const kindLabel = status.phase === "ready"
    ? status.kind === "splat" ? text(`Gaussian splat · ${countText(text, status.count)} splats`, `高斯泼溅 · ${countText(text, status.count)} 个点`)
      : status.kind === "points" ? text(`Point cloud · ${countText(text, status.count)} points`, `点云 · ${countText(text, status.count)} 个点`)
        : text(`${ext} · ${countText(text, status.count)} triangles`, `${ext} · ${countText(text, status.count)} 个三角面`)
    : null;
  return (
    <div className="flex h-full min-h-0 flex-col">
      <PreviewToolbar label={text("3D view controls", "3D 视图控制")}>
        <ToolbarButton icon={Focus} label={text("Reset view", "重置视角")} disabled={status.phase !== "ready"} onClick={() => actions.current?.reset()} />
        <ToolbarButton icon={FlipVertical2} label={text("Flip upside down", "上下翻转")} pressed={flipped} disabled={status.phase !== "ready"}
          onClick={() => { const next = !flipped; setFlipped(next); actions.current?.flip(next); }} />
        {status.phase === "ready" && status.kind === "mesh" && (
          <ToolbarButton icon={Box} label={text("Wireframe", "线框")} pressed={wire}
            onClick={() => { const next = !wire; setWire(next); actions.current?.wire(next); }} />
        )}
        <ToolbarSeparator />
        <span className={styles.meta} data-tip={text("Drag to orbit · right-drag to pan · wheel to zoom", "拖动旋转 · 右键平移 · 滚轮缩放")}>
          {kindLabel ?? (status.phase === "loading" ? text("Loading model…", "正在加载模型…") : ext)}</span>
        <ToolbarSpacer />
        {!hideDownload && <ToolbarButton icon={Download} label={text("Download", "下载")} href={sourceUrl} download={name} />}
      </PreviewToolbar>
      <div ref={host} className="relative min-h-0 flex-1 overflow-hidden" aria-label={name} role="img">
        {status.phase === "failed" && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 p-4 text-center">
            <p role="alert">{failureText(status.message, text)}</p>
            <a href={sourceUrl} download={name}>{text("Download original", "下载原文件")}</a>
          </div>
        )}
      </div>
    </div>
  );
}

function failureText(message: string, text: (en: string, zh: string) => string): string {
  if (/DRACOLoader/i.test(message)) return text("This model is Draco-compressed, which this viewer cannot read yet.", "这个模型用了 Draco 压缩，预览暂时还读不了。");
  if (message === "SPLAT_DECODER_TIMEOUT") return text("The Gaussian-splat decoder did not start. This page may not allow WebAssembly workers.", "高斯泼溅解码器没能启动，可能是页面不允许 WebAssembly worker。");
  if (/KTX2Loader/i.test(message)) return text("This model uses KTX2 textures, which this viewer cannot read yet.", "这个模型用了 KTX2 贴图，预览暂时还读不了。");
  return text(`This model could not be shown: ${message}`, `无法显示这个模型：${message}`);
}

async function loadModel(
  buffer: ArrayBuffer,
  path: string,
  resolve: (relative: string) => string | null,
  renderer: THREE.WebGLRenderer,
  scene: THREE.Scene,
  disposers: (() => void)[],
): Promise<Loaded> {
  const ext = fileExtension(path);
  const loader = modelLoader(ext);
  const manager = new THREE.LoadingManager();
  // Relative files resolve next to the model in the project; anything
  // the host cannot reach is replaced by an empty URL and fails alone.
  manager.setURLModifier((url) => {
    if (url.startsWith("data:") || url.startsWith("blob:")) return url;
    return resolve(url) ?? url;
  });

  const bytes = new Uint8Array(buffer);
  const header = ext === "ply" ? plyHeader(bytes) : null;
  if (loader === "splat" || (header && isGaussianPlyHeader(header))) {
    const { SparkRenderer, SplatMesh } = await import("@sparkjsdev/spark");
    const spark = new SparkRenderer({ renderer });
    scene.add(spark);
    const format = splatFormat(ext);
    const mesh = new SplatMesh({ fileBytes: buffer, fileType: (format ?? undefined) as SplatFileType | undefined });
    // Spark decodes in WebAssembly workers; if the page may not start
    // them, its promise never settles, so give up instead of spinning.
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      await Promise.race([mesh.initialized, new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error("SPLAT_DECODER_TIMEOUT")), 45_000);
      })]);
    } catch (failure) {
      mesh.dispose();
      spark.removeFromParent();
      throw failure;
    } finally { clearTimeout(timer); }
    disposers.push(() => { mesh.dispose(); spark.removeFromParent(); });
    return { object: mesh, box: mesh.getBoundingBox(true), kind: "splat", count: mesh.packedSplats?.numSplats ?? 0 };
  }

  let object: THREE.Object3D;
  switch (loader) {
    case "gltf": {
      const { GLTFLoader } = await import("three/addons/loaders/GLTFLoader.js");
      const { MeshoptDecoder } = await import("three/addons/libs/meshopt_decoder.module.js");
      const gltf = new GLTFLoader(manager).setMeshoptDecoder(MeshoptDecoder);
      object = (await gltf.parseAsync(buffer, "")).scene;
      break;
    }
    case "obj": {
      const { OBJLoader } = await import("three/addons/loaders/OBJLoader.js");
      object = new OBJLoader(manager).parse(new TextDecoder().decode(bytes));
      // Without its .mtl an OBJ gets flat white Phong; give it the same
      // shaded surface as an STL so its form reads.
      object.traverse((node) => {
        const mesh = node as THREE.Mesh;
        if (!mesh.isMesh) return;
        const old = mesh.material;
        const plain = (Array.isArray(old) ? old : [old]).every((one) => !(one as THREE.MeshPhongMaterial).map);
        if (!plain) return;
        for (const one of Array.isArray(old) ? old : [old]) one.dispose();
        mesh.material = surface(Boolean(mesh.geometry.getAttribute("color")));
      });
      break;
    }
    case "fbx": {
      const { FBXLoader } = await import("three/addons/loaders/FBXLoader.js");
      object = new FBXLoader(manager).parse(buffer, "");
      break;
    }
    case "3mf": {
      const { ThreeMFLoader } = await import("three/addons/loaders/3MFLoader.js");
      object = new ThreeMFLoader(manager).parse(buffer);
      break;
    }
    case "stl": {
      const { STLLoader } = await import("three/addons/loaders/STLLoader.js");
      const geometry = new STLLoader(manager).parse(buffer);
      geometry.computeVertexNormals();
      object = new THREE.Mesh(geometry, surface(Boolean(geometry.getAttribute("color"))));
      break;
    }
    case "ply": {
      const { PLYLoader } = await import("three/addons/loaders/PLYLoader.js");
      const geometry = new PLYLoader(manager).parse(buffer);
      const colored = Boolean(geometry.getAttribute("color"));
      if (geometry.index) {
        if (!geometry.getAttribute("normal")) geometry.computeVertexNormals();
        object = new THREE.Mesh(geometry, surface(colored));
      } else {
        object = new THREE.Points(geometry, new THREE.PointsMaterial({ vertexColors: colored, sizeAttenuation: true, size: 0.01 }));
      }
      break;
    }
    default:
      throw new Error(`.${ext}`);
  }
  object.updateMatrixWorld(true);
  const box = new THREE.Box3().setFromObject(object);
  if (box.isEmpty()) throw new Error("empty model");
  let triangles = 0;
  let points = 0;
  object.traverse((node) => {
    const geometry = (node as THREE.Mesh).geometry as THREE.BufferGeometry | undefined;
    if (!geometry) return;
    if ((node as THREE.Points).isPoints) points += geometry.getAttribute("position")?.count ?? 0;
    else triangles += (geometry.index?.count ?? geometry.getAttribute("position")?.count ?? 0) / 3;
  });
  return points > 0 && triangles === 0
    ? { object, box, kind: "points", count: points }
    : { object, box, kind: "mesh", count: Math.round(triangles) };
}

function surface(vertexColors: boolean): THREE.MeshStandardMaterial {
  return new THREE.MeshStandardMaterial({ vertexColors, color: new THREE.Color().setScalar(vertexColors ? 1 : 0.75), metalness: 0.05, roughness: 0.6, side: THREE.DoubleSide });
}
