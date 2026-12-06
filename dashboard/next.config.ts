import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Standalone output for the Docker image (docker-compose.override.yml).
  output: "standalone",
};

export default nextConfig;