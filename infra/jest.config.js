/** @type {import('jest').Config} */
module.exports = {
  testEnvironment: "node",
  roots: ["<rootDir>/test"],
  testMatch: ["**/*.test.ts"],
  transform: {
    "^.+\\.tsx?$": ["ts-jest", { tsconfig: "<rootDir>/tsconfig.json" }],
  },
  // aws-cdk-lib's jsii runtime starts a child process per worker; running
  // single-threaded avoids "worker process failed to exit gracefully" noise
  // from that runtime and is, empirically, much faster for this suite too.
  maxWorkers: 1,
};
