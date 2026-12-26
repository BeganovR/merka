import { XiaomiS400Adapter } from '/app/dist/scales/xiaomi-s400.js';
import { FileExporter } from '/app/dist/exporters/file.js';
import { METRICS, METRIC_KEYS } from '/app/dist/exporters/metrics.js';

const adapter = XiaomiS400Adapter.prototype;
const decode = adapter.toReading;
const compute = adapter.computeMetrics;
if (typeof decode !== 'function' || typeof compute !== 'function' || !FileExporter.prototype.appendJsonl) {
  throw new Error('Unsupported S400 adapter');
}
const valid = value => Number.isInteger(value) && value >= 51 && value <= 176;
adapter.toReading = function (frame, counter) {
  const reading = decode.call(this, frame, counter);
  if (reading && valid(frame.heartRate)) reading.heartRate = frame.heartRate;
  return reading;
};
adapter.computeMetrics = function (reading, profile) {
  const result = compute.call(this, reading, profile);
  return valid(reading.heartRate) ? {...result, heartRate: reading.heartRate} : result;
};
METRICS.heartRate ??= {column: 'heart_rate', optional: true};
if (!METRIC_KEYS.includes('heartRate')) METRIC_KEYS.push('heartRate');
