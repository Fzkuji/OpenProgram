import assert from "node:assert/strict";
import test from "node:test";

import { installLoader, STUBS } from "../../../_support/load.mjs";

installLoader({ stubs: { "@/lib/i18n": STUBS.i18n } });
const { MAX_IMAGE_BYTES, imagePreviewDataUrl, readImageFile } = await import("../../../../components/chat/composer/attach/image/image-attach.ts");

test("the preview shows the attached bytes", () => {
  assert.equal(imagePreviewDataUrl({ data: "bytes", media_type: "image/jpeg" }), "data:image/jpeg;base64,bytes");
  assert.equal(imagePreviewDataUrl({ data: "" }), null);
});

test("a file over the 32 MiB attach cap or of another type is rejected", async () => {
  await assert.rejects(readImageFile({ type: "image/png", size: MAX_IMAGE_BYTES + 10 }), /32/);
  await assert.rejects(readImageFile({ type: "application/pdf", size: 12 }), /unsupported image type/);
});

test("a large image goes to the Worker as it is, which scales it", async () => {
  const previous = new Map(["FileReader", "createImageBitmap", "document"].map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  let created = 0, closed = 0;
  try {
    globalThis.FileReader = class {
      readAsDataURL(blob) {
        blob.arrayBuffer().then((bytes) => {
          this.result = `data:${blob.type};base64,${Buffer.from(bytes).toString("base64")}`;
          this.onload();
        });
      }
    };
    globalThis.createImageBitmap = async (_file, options) => {
      created++;
      return { width: options?.resizeWidth ?? 9000, height: options?.resizeHeight ?? 1000, close() { closed++; } };
    };
    globalThis.document = {
      createElement: () => ({
        getContext: (type) => type === "2d" ? { drawImage() {} } : null,
        toBlob(callback, type) { callback(new Blob(["thumbnail"], { type })); },
      }),
    };
    const value = await readImageFile(new Blob(["original bytes"], { type: "image/png" }), "large.png");
    assert.deepEqual(value.attachment, {
      type: "image",
      data: Buffer.from("original bytes").toString("base64"),
      media_type: "image/png",
      filename: "large.png",
    });
    assert.equal(created, closed, "all decoded bitmaps must be released");
    URL.revokeObjectURL(value.previewUrl);
    globalThis.createImageBitmap = async () => { throw new Error("invalid image"); };
    await assert.rejects(readImageFile(new Blob(["broken"], { type: "image/png" }), "broken.png"), /decode failed/);
  } finally {
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  }
});
