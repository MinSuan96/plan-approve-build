import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Standalone output for the Docker image (docker-compose.override.yml).
  output: "standalone",
  // Next 16 + Turbopack: Tailwind is wired via a loader rule (per the bundled
  // CSS guide), not a postcss.config — without this, *.css bypasses the
  // Tailwind compiler and no utility classes are generated.
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
      },
    },
  },
};

export default nextConfig;