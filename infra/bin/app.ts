#!/usr/bin/env node
import { App } from "aws-cdk-lib";
import { buildApp } from "../lib/build-app";
import { loadConfig } from "../lib/config";

const app = new App();
const config = loadConfig(app);
buildApp(app, config);
