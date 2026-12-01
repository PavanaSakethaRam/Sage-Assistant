import { execFileSync } from "node:child_process";
import { cp, readdir } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import type { ForgeConfig } from "@electron-forge/shared-types";
import { WindowsSafeMakerZIP } from "./scripts/windows-zip-maker";
import { VitePlugin } from "@electron-forge/plugin-vite";
import { FusesPlugin } from "@electron-forge/plugin-fuses";
import { FuseVersion, FuseV1Options } from "@electron/fuses";
export async function copyStagedResources(
  staging: string,
  resources: string,
): Promise<void> {
  await Promise.all(
    ["core", "copilot", "gh", "notices", "editor-extension"].map((name) =>
      cp(join(staging, name), join(resources, name), {
        recursive: true,
        verbatimSymlinks: true,
      }),
    ),
  );
}

const config: ForgeConfig = {
  packagerConfig: {
    asar: true,
    download: { cacheRoot: resolve(".cache/electron") },
    // Copy beside app.asar before signing. Packager's default resource copy
    // turns relative symlinks into absolute paths back to the build checkout.
    afterAsar: [
      ({ buildPath }) =>
        copyStagedResources(resolve(".runtime/package"), dirname(buildPath)),
    ],
  },
  hooks: {
    postPackage: async (_config, { platform, outputPaths }) => {
      if (platform !== "darwin") return;
      for (const outputPath of outputPaths) {
        const app = join(outputPath, "Sage.app");
        const frameworks = join(app, "Contents", "Frameworks");
        const helpers = (await readdir(frameworks, { withFileTypes: true }))
          .filter((entry) => entry.isDirectory() && entry.name.endsWith(".app"))
          .map((entry) => join(frameworks, entry.name));
        // Packager rewrites the app and helper plists after the fuse hook signs
        // Electron. Reseal the finished bundles from the inside out.
        for (const bundle of [...helpers, app]) {
          execFileSync(
            "/usr/bin/codesign",
            [
              "--force",
              "--sign",
              "-",
              "--preserve-metadata=entitlements,requirements,flags,runtime",
              bundle,
            ],
            { stdio: "inherit" },
          );
        }
        execFileSync(
          "/usr/bin/codesign",
          ["--verify", "--deep", "--strict", app],
          {
            stdio: "inherit",
          },
        );
      }
    },
  },
  makers: [new WindowsSafeMakerZIP({}, ["darwin", "win32"])],
  plugins: [
    new VitePlugin({
      build: [
        {
          entry: "desktop/main/index.ts",
          config: "vite.main.config.ts",
          target: "main",
        },
        {
          entry: "desktop/preload/index.ts",
          config: "vite.preload.config.ts",
          target: "preload",
        },
      ],
      renderer: [{ name: "main_window", config: "vite.renderer.config.ts" }],
    }),
    new FusesPlugin({
      version: FuseVersion.V1,
      [FuseV1Options.RunAsNode]: false,
      [FuseV1Options.EnableNodeOptionsEnvironmentVariable]: false,
      [FuseV1Options.EnableNodeCliInspectArguments]: false,
      [FuseV1Options.EnableEmbeddedAsarIntegrityValidation]: true,
      [FuseV1Options.OnlyLoadAppFromAsar]: true,
    }),
  ],
};
export default config;
