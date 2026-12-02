import type { NextConfig } from "next";

const config: NextConfig = {
  agentRules: false,
  // The rewrite carries SSE responses whose frames must reach the client as they are sent.
  compress: false,
  async rewrites() {
    const backend = process.env.BACKEND_URL ?? "http://127.0.0.1:8000";
    // Every backend route is reached as /api/<route> (docs/CONTRACTS.md section 3).
    return [{ source: "/api/:path*", destination: `${backend}/:path*` }];
  },
};

export default config;
