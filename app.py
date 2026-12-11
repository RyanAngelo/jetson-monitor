from datetime import datetime, timedelta
import functools
import math
import re
import socket
import subprocess
import platform
import time
import logging
import sqlite3
import os
import threading

from flask import Flask, render_template, jsonify, request
import psutil
import pynvml

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Constants
TEGRASTATS_INTERVAL = 1000
MEMORY_PRESSURE_WEIGHTS = {
    'memory_usage': 0.7,
    'swap_usage': 0.2,
    'available': 0.1
}
LOW_MEMORY_THRESHOLD = 50
LOW_SWAP_THRESHOLD = 20
MAX_PRESSURE_CAP = 50
BYTES_PER_MB = 1024 * 1024
BYTES_PER_KB = 1024
SECONDS_PER_HOUR = 3600
SECONDS_PER_MINUTE = 60
JETSON_MODEL_PATH = '/proc/device-tree/model'
CPU_THROTTLE_COUNT_PATH = '/sys/devices/system/cpu/cpu0/thermal_throttle/core_throttle_count'
DB_PATH = os.path.join(os.path.dirname(__file__), 'metrics.db')
DB_RETENTION_DAYS = 7
# /history downsamples so a response never carries more than roughly this many points.
HISTORY_MAX_POINTS = 720
TOTAL_POWER_RAILS = ('VDD_IN', 'POM_5V_IN')
GPU_POWER_RAILS = ('VDD_CPU_GPU_CV', 'VDD_GPU_SOC', 'VDD_GPU', 'POM_5V_GPU')
NV_TEGRA_RELEASE_PATH = '/etc/nv_tegra_release'
# Matches tegrastats power rails, e.g. "VDD_IN 5000mW/5000mW" (Orin) or "POM_5V_IN 3000/3000" (Nano).
POWER_RAIL_RE = re.compile(r'\b((?:VDD|VIN|POM)_[A-Z0-9_]+)\s+(\d+)(?:mW)?(?:/\d+(?:mW)?)?')
# How often the server persists metrics while running (independent of the dashboard).
METRICS_COLLECTION_INTERVAL_SEC = max(
    1, int(os.environ.get('JETSON_MONITOR_COLLECTION_INTERVAL', '5'))
)
# None = non-blocking (since last call); set JETSON_MONITOR_CPU_INTERVAL=1 to restore ~1s blocking sample.
_raw_cpu_iv = os.environ.get('JETSON_MONITOR_CPU_INTERVAL', '')
CPU_PERCENT_INTERVAL = None if _raw_cpu_iv == '' else float(_raw_cpu_iv)

app = Flask(__name__, static_folder='static')

_metrics_collector_lock = threading.Lock()
_metrics_collector_started = False
_last_metrics_lock = threading.Lock()
_last_metrics_snapshot = None
# Set once the collector has stored its first snapshot.
_first_snapshot_ready = threading.Event()
FIRST_SNAPSHOT_WAIT_SEC = 3
CPU_PRIME_SEC = 0.5


def _metrics_collection_loop():
    global _last_metrics_snapshot
    # psutil keeps the non-blocking cpu_percent() baseline per thread, and the first call
    # in a thread always returns 0.0. Prime it here so the first real sample is meaningful.
    if CPU_PERCENT_INTERVAL is None:
        psutil.cpu_percent(interval=None)
        psutil.cpu_percent(interval=None, percpu=True)
        time.sleep(CPU_PRIME_SEC)
    while True:
        try:
            with app.app_context():
                data = get_system_metrics()
                with _last_metrics_lock:
                    _last_metrics_snapshot = data
                _first_snapshot_ready.set()
                save_metrics_to_db(data)
        except Exception:
            logger.exception('Background metrics collection failed')
        time.sleep(METRICS_COLLECTION_INTERVAL_SEC)


def _ensure_metrics_collector():
    """Start a daemon thread that writes metrics to SQLite while the app process runs."""
    global _metrics_collector_started
    if app.config.get('TESTING'):
        return
    with _metrics_collector_lock:
        if _metrics_collector_started:
            return
        _metrics_collector_started = True
        thread = threading.Thread(
            target=_metrics_collection_loop,
            name='metrics-collector',
            daemon=True,
        )
        thread.start()
        logger.info(
            'Background metrics collection started (every %ss)',
            METRICS_COLLECTION_INTERVAL_SEC,
        )


def init_db():
    """Initialize the SQLite database and create the metrics table if needed."""
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                cpu_percent REAL,
                memory_percent REAL,
                disk_percent REAL,
                memory_pressure REAL,
                swap_percent REAL,
                gpu_utilization REAL,
                gpu_temperature REAL,
                cpu_temperature REAL,
                total_power REAL,
                gpu_power REAL,
                sent_speed REAL,
                recv_speed REAL
            )
        ''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_timestamp ON metrics(timestamp)')
        conn.commit()


def save_metrics_to_db(metrics):
    """Persist a metrics snapshot to the database and purge old records."""
    gpu = metrics.get('gpu_metrics', {})
    net = metrics.get('network', {})
    mem_p = metrics.get('memory_pressure', {})
    has_gpu = not gpu.get('error')

    row = (
        metrics['timestamp'],
        metrics.get('cpu_percent'),
        metrics.get('memory_percent'),
        metrics.get('disk_percent'),
        mem_p.get('memory_pressure'),
        mem_p.get('swap', {}).get('percent'),
        gpu.get('gpu_utilization') if has_gpu else None,
        gpu.get('gpu_temperature') if has_gpu else None,
        gpu.get('cpu_temperature') if has_gpu else None,
        gpu.get('total_power') if has_gpu else None,
        gpu.get('gpu_power') if has_gpu else None,
        net.get('sent_speed'),
        net.get('recv_speed'),
    )

    cutoff = (datetime.now() - timedelta(days=DB_RETENTION_DAYS)).strftime('%Y-%m-%d %H:%M:%S')

    try:
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.execute('''
                INSERT INTO metrics (timestamp, cpu_percent, memory_percent, disk_percent,
                    memory_pressure, swap_percent, gpu_utilization, gpu_temperature,
                    cpu_temperature, total_power, gpu_power, sent_speed, recv_speed)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', row)
            conn.execute('DELETE FROM metrics WHERE timestamp < ?', (cutoff,))
            conn.commit()
    except sqlite3.Error as e:
        logger.error("Database error saving metrics: %s", str(e))


init_db()

def is_jetson():
    """Check if the system is a Jetson device."""
    try:
        with open(JETSON_MODEL_PATH, 'r') as f:
            model = f.read().lower()
            return 'jetson' in model
    except (FileNotFoundError, PermissionError, OSError):
        return False

def _run_tegrastats():
    """Run tegrastats and return the first line of output."""
    process = subprocess.Popen(
        ['tegrastats', '--interval', str(TEGRASTATS_INTERVAL)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )
    stats = process.stdout.readline().strip()
    process.terminate()
    process.wait(timeout=1)
    return stats

def parse_tegrastats_value(stats, key, unit=''):
    """Parse a value from tegrastats output."""
    try:
        if key in stats:
            part = stats.split(key)[1].split(unit)[0].strip()
            return float(part)
    except (ValueError, IndexError):
        logger.debug(f"Could not parse {key} value from tegrastats output")
    return None

def _parse_ram_from_tegrastats(stats):
    """Parse RAM usage fields from a tegrastats output line."""
    if 'RAM' not in stats:
        return {}
    try:
        ram_part = stats.split('RAM')[1].split('MB')[0].strip()
        used, total = ram_part.split('/')
        used_f, total_f = float(used), float(total)
        return {
            'ram_used': used_f,
            'ram_total': total_f,
            'ram_percent': (used_f / total_f) * 100,
        }
    except (ValueError, IndexError):
        logger.debug("Could not parse RAM information from tegrastats")
        return {}

def _parse_cpu_cores_from_tegrastats(stats):
    """Parse per-core CPU usage and frequency from a tegrastats output line."""
    if 'CPU [' not in stats:
        return {}
    try:
        cpu_part = stats.split('CPU [')[1].split(']')[0]
        cpu_cores = []
        for core in cpu_part.split(','):
            core = core.strip()
            if core == 'off':
                cpu_cores.append({'usage': None, 'frequency': None, 'online': False})
                continue
            try:
                usage = float(core.split('@')[0].strip('%'))
                freq = float(core.split('@')[1])
                cpu_cores.append({'usage': usage, 'frequency': freq, 'online': True})
            except (ValueError, IndexError):
                continue
        return {'cpu_cores': cpu_cores}
    except (ValueError, IndexError):
        logger.debug("Could not parse CPU information from tegrastats")
        return {}

def _parse_power_rails_from_tegrastats(stats):
    """Parse every power rail (current reading, mW) from a tegrastats output line."""
    rails = {name: float(current) for name, current in POWER_RAIL_RE.findall(stats)}
    return {'power_rails': rails} if rails else {}

def get_jetson_gpu_metrics(tegrastats_line=None):
    """Get GPU metrics using tegrastats for Jetson devices.

    If tegrastats_line is provided (from a single shared sample), it is parsed instead of spawning tegrastats again.
    """
    try:
        stats = tegrastats_line if tegrastats_line is not None else _run_tegrastats()
        logger.debug("Processing tegrastats line: %s", stats)
        
        metrics = {}
        
        # Extract GR3D_FREQ (GPU usage)
        gpu_util = parse_tegrastats_value(stats, 'GR3D_FREQ', '%')
        if gpu_util is not None:
            metrics['gpu_utilization'] = gpu_util
        
        # Extract temperatures
        gpu_temp = parse_tegrastats_value(stats, 'gpu@', 'C')
        if gpu_temp is not None:
            metrics['gpu_temperature'] = gpu_temp
        
        cpu_temp = parse_tegrastats_value(stats, 'cpu@', 'C')
        if cpu_temp is not None:
            metrics['cpu_temperature'] = cpu_temp
        
        # Extract power information
        total_power = parse_tegrastats_value(stats, 'VDD_IN', 'mW')
        if total_power is not None:
            metrics['total_power'] = total_power
        
        gpu_power = parse_tegrastats_value(stats, 'VDD_CPU_GPU_CV', 'mW')
        if gpu_power is not None:
            metrics['gpu_power'] = gpu_power
        
        # Extract RAM and CPU core information
        metrics.update(_parse_ram_from_tegrastats(stats))
        metrics.update(_parse_cpu_cores_from_tegrastats(stats))
        metrics.update(_parse_power_rails_from_tegrastats(stats))
        # Older boards (e.g. Nano) name their rails differently; fill the headline fields from them.
        rails = metrics.get('power_rails', {})
        if 'total_power' not in metrics:
            total = next((rails[r] for r in TOTAL_POWER_RAILS if r in rails), None)
            if total is not None:
                metrics['total_power'] = total
        if 'gpu_power' not in metrics:
            gpu = next((rails[r] for r in GPU_POWER_RAILS if r in rails), None)
            if gpu is not None:
                metrics['gpu_power'] = gpu
        
        return metrics
            
    except (subprocess.SubprocessError, ValueError) as e:
        logger.error("Error getting Jetson GPU metrics: %s", str(e))
        return {'error': 'Failed to get GPU metrics'}

def get_nvidia_gpu_metrics():
    """Get GPU metrics using NVML for standard NVIDIA GPUs."""
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        info = pynvml.nvmlDeviceGetMemoryInfo(handle)
        gpu_utilization = pynvml.nvmlDeviceGetUtilizationRates(handle)
        return {
            'gpu_utilization': gpu_utilization.gpu,
            'gpu_memory_percent': (info.used / info.total) * 100,
            'gpu_memory_used': info.used / BYTES_PER_MB,  # Convert to MB
            'gpu_memory_total': info.total / BYTES_PER_MB  # Convert to MB
        }
    except pynvml.NVMLError as e:
        logger.error("Error getting NVIDIA GPU metrics: %s", str(e))
        return {'error': f'Failed to get GPU metrics: {str(e)}'}

def get_gpu_metrics(jetson_tegrastats_line=None):
    """Get GPU metrics based on the platform."""
    if is_jetson():
        return get_jetson_gpu_metrics(tegrastats_line=jetson_tegrastats_line)
    else:
        try:
            pynvml.nvmlInit()
            return get_nvidia_gpu_metrics()
        except pynvml.NVMLError:
            return {'error': 'No NVIDIA GPU detected'}

def calculate_memory_pressure(memory, swap):
    """Calculate memory pressure score based on memory and swap usage."""
    # Calculate memory pressure score (0-100)
    # Factors: memory usage, swap usage, and available memory
    memory_usage_component = memory.percent * MEMORY_PRESSURE_WEIGHTS['memory_usage']
    swap_component = swap.percent * MEMORY_PRESSURE_WEIGHTS['swap_usage']
    available_component = (100 - (memory.available / memory.total * 100)) * MEMORY_PRESSURE_WEIGHTS['available']
    
    logger.debug("Memory pressure components: Memory=%.1f, Swap=%.1f, Available=%.1f",
                memory_usage_component, swap_component, available_component)
    
    memory_pressure = memory_usage_component + swap_component + available_component
    
    # Cap the pressure at 100 and ensure it's not negative
    memory_pressure = min(100, max(0, memory_pressure))
    
    # If memory usage is low (< 50%) and swap usage is low (< 20%), 
    # cap the pressure at 50 to better reflect system state
    if memory.percent < LOW_MEMORY_THRESHOLD and swap.percent < LOW_SWAP_THRESHOLD:
        memory_pressure = min(memory_pressure, MAX_PRESSURE_CAP)
        logger.debug("Low memory and swap usage detected, capping pressure at %d", MAX_PRESSURE_CAP)
    
    logger.debug("Final pressure score: %.1f", memory_pressure)
    return round(memory_pressure, 1)

def get_memory_pressure_metrics():
    """Get memory pressure and swap metrics."""
    try:
        memory = psutil.virtual_memory()
        swap = psutil.swap_memory()
        
        # Debug logging
        logger.debug("Memory: %.1f%% used, %.1f MB available", 
                    memory.percent, memory.available / BYTES_PER_MB)
        logger.debug("Swap: %.1f%% used, %.1f MB used", 
                    swap.percent, swap.used / BYTES_PER_MB)
        
        memory_pressure = calculate_memory_pressure(memory, swap)
        
        return {
            'memory_pressure': memory_pressure,
            'swap': {
                'used': swap.used / BYTES_PER_MB,  # Convert to MB
                'total': swap.total / BYTES_PER_MB,  # Convert to MB
                'percent': swap.percent,
                'free': swap.free / BYTES_PER_MB  # Convert to MB
            },
            'memory': {
                'available': memory.available / BYTES_PER_MB,  # Convert to MB
                'total': memory.total / BYTES_PER_MB,  # Convert to MB
                'percent': memory.percent
            }
        }
    except Exception as e:
        logger.error("Error getting memory pressure metrics: %s", str(e))
        return {
            'memory_pressure': 0,
            'swap': {'used': 0, 'total': 0, 'percent': 0, 'free': 0},
            'memory': {'available': 0, 'total': 0, 'percent': 0}
        }

def get_thermal_throttling_status(jetson_tegrastats_line=None):
    """Get thermal throttling status for CPU and GPU."""
    try:
        # For Jetson devices, we can get this from tegrastats
        if is_jetson():
            stats = (
                jetson_tegrastats_line
                if jetson_tegrastats_line is not None
                else _run_tegrastats()
            )
            
            # Check for thermal throttling indicators in tegrastats output
            cpu_throttled = 'CPU_THROTTLE' in stats
            gpu_throttled = 'GPU_THROTTLE' in stats
            
            return {
                'cpu_throttled': cpu_throttled,
                'gpu_throttled': gpu_throttled,
                'status': 'Throttled' if (cpu_throttled or gpu_throttled) else 'Normal'
            }
        else:
            # For non-Jetson systems, we can check CPU thermal throttling
            try:
                with open(CPU_THROTTLE_COUNT_PATH, 'r') as f:
                    throttle_count = int(f.read().strip())
                return {
                    'cpu_throttled': throttle_count > 0,
                    'gpu_throttled': False,  # We don't have GPU throttling info for non-Jetson
                    'status': 'Throttled' if throttle_count > 0 else 'Normal'
                }
            except (FileNotFoundError, PermissionError, ValueError):
                return {
                    'cpu_throttled': False,
                    'gpu_throttled': False,
                    'status': 'Unknown'
                }
    except Exception as e:
        logger.error("Error getting thermal throttling status: %s", str(e))
        return {
            'cpu_throttled': False,
            'gpu_throttled': False,
            'status': 'Error'
        }

def format_bytes(bytes_value):
    """Format bytes into human readable format with appropriate units."""
    if bytes_value >= BYTES_PER_MB * 1024:  # GB
        return f"{bytes_value / (BYTES_PER_MB * 1024):.2f} GB"
    elif bytes_value >= BYTES_PER_MB:  # MB
        return f"{bytes_value / BYTES_PER_MB:.1f} MB"
    elif bytes_value >= BYTES_PER_KB:  # KB
        return f"{bytes_value / BYTES_PER_KB:.1f} KB"
    else:
        return f"{bytes_value} B"

def format_uptime(uptime_seconds):
    """Format uptime in seconds to human readable format."""
    hours = uptime_seconds // SECONDS_PER_HOUR
    minutes = (uptime_seconds % SECONDS_PER_HOUR) // SECONDS_PER_MINUTE
    seconds = uptime_seconds % SECONDS_PER_MINUTE
    return f"{hours}h {minutes}m {seconds}s"

def get_network_metrics():
    """Get network metrics including throughput calculation."""
    net_io = psutil.net_io_counters()
    current_time = time.time()
    
    # Calculate network throughput if we have previous values
    if not hasattr(get_network_metrics, 'prev_net_io'):
        get_network_metrics.prev_net_io = net_io
        get_network_metrics.prev_time = current_time
        sent_speed = 0
        recv_speed = 0
    else:
        time_diff = current_time - get_network_metrics.prev_time
        if time_diff > 0:
            sent_speed = (net_io.bytes_sent - get_network_metrics.prev_net_io.bytes_sent) / time_diff
            recv_speed = (net_io.bytes_recv - get_network_metrics.prev_net_io.bytes_recv) / time_diff
        else:
            sent_speed = 0
            recv_speed = 0
        
        get_network_metrics.prev_net_io = net_io
        get_network_metrics.prev_time = current_time
    
    return {
        'bytes_sent': net_io.bytes_sent,
        'bytes_recv': net_io.bytes_recv,
        'bytes_sent_human': format_bytes(net_io.bytes_sent),
        'bytes_recv_human': format_bytes(net_io.bytes_recv),
        'sent_speed': sent_speed,
        'recv_speed': recv_speed,
        'sent_speed_human': f"{sent_speed / BYTES_PER_KB:.1f} KB/s",
        'recv_speed_human': f"{recv_speed / BYTES_PER_KB:.1f} KB/s"
    }

def get_cpu_cores(gpu_metrics):
    """Per-core CPU usage/frequency: from tegrastats on Jetson, otherwise from psutil."""
    cores = gpu_metrics.get('cpu_cores') if isinstance(gpu_metrics, dict) else None
    if cores:
        return cores
    try:
        usages = psutil.cpu_percent(interval=None, percpu=True)
        try:
            freqs = psutil.cpu_freq(percpu=True) or []
        except (AttributeError, NotImplementedError, OSError):
            freqs = []
        if not isinstance(usages, (list, tuple)):
            return []
        # Only trust per-core frequencies when psutil returns one per core (some OSes return one total).
        per_core_freqs = len(freqs) == len(usages)
        return [
            {
                'usage': usage,
                'frequency': freqs[i].current if per_core_freqs else None,
                'online': True,
            }
            for i, usage in enumerate(usages)
        ]
    except Exception as e:  # psutil can raise platform-specific errors here
        logger.debug("Could not read per-core CPU usage: %s", e)
        return []

def get_system_metrics():
    """Collect and return system metrics including CPU, memory, disk, and GPU usage."""
    # CPU metrics
    cpu_percent = psutil.cpu_percent(interval=CPU_PERCENT_INTERVAL)

    # Memory metrics
    memory = psutil.virtual_memory()
    memory_percent = memory.percent
    
    # Get memory pressure metrics
    memory_pressure_metrics = get_memory_pressure_metrics()

    jetson_line = _run_tegrastats() if is_jetson() else None

    # Get thermal throttling status (reuse one tegrastats line on Jetson)
    thermal_status = get_thermal_throttling_status(jetson_tegrastats_line=jetson_line)

    # Disk metrics
    disk = psutil.disk_usage('/')
    disk_percent = disk.percent

    # Network metrics
    network_metrics = get_network_metrics()

    # Uptime
    uptime_seconds = int(time.time() - psutil.boot_time())
    uptime_str = format_uptime(uptime_seconds)

    # GPU metrics (reuse same tegrastats line on Jetson)
    gpu_metrics = get_gpu_metrics(jetson_tegrastats_line=jetson_line)

    result = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'cpu_percent': cpu_percent,
        'memory_percent': memory_percent,
        'disk_percent': disk_percent,
        'uptime': uptime_str,
        'network': network_metrics,
        'gpu_metrics': gpu_metrics,
        'platform': {
            'system': platform.system(),
            'machine': platform.machine(),
            'is_jetson': is_jetson()
        },
        'memory_pressure': memory_pressure_metrics,
        'thermal_status': thermal_status,
        'cpu_cores': get_cpu_cores(gpu_metrics),
    }
    return result

@app.route('/')
def index():
    """Render the main dashboard page."""
    _ensure_metrics_collector()
    return render_template('index.html')

@app.route('/metrics')
def metrics():
    """Return current system metrics as JSON (historical samples are written by a background task)."""
    _ensure_metrics_collector()
    # Sampling here at the same moment as the collector would make the second
    # non-blocking cpu_percent() call return ~0%, so wait briefly for its first snapshot.
    if _metrics_collector_started:
        _first_snapshot_ready.wait(timeout=FIRST_SNAPSHOT_WAIT_SEC)
    with _last_metrics_lock:
        snap = _last_metrics_snapshot
    if snap is not None:
        return jsonify(snap)
    return jsonify(get_system_metrics())


HISTORY_COLUMNS = (
    'cpu_percent', 'memory_percent', 'disk_percent', 'memory_pressure', 'swap_percent',
    'gpu_utilization', 'gpu_temperature', 'cpu_temperature', 'total_power', 'gpu_power',
    'sent_speed', 'recv_speed',
)


def history_bucket_seconds(minutes):
    """Bucket width that keeps a history window at or under HISTORY_MAX_POINTS points."""
    return max(
        METRICS_COLLECTION_INTERVAL_SEC,
        math.ceil(minutes * SECONDS_PER_MINUTE / HISTORY_MAX_POINTS),
    )


def fetch_history(minutes):
    """Return (bucket_seconds, rows) for the last `minutes`, averaged into buckets when needed."""
    bucket = history_bucket_seconds(minutes)
    cutoff = (datetime.now() - timedelta(minutes=minutes)).strftime('%Y-%m-%d %H:%M:%S')
    cols = ', '.join(HISTORY_COLUMNS)
    if bucket <= METRICS_COLLECTION_INTERVAL_SEC:
        query = f'SELECT timestamp, {cols} FROM metrics WHERE timestamp >= ? ORDER BY timestamp ASC'
        params = (cutoff,)
    else:
        averages = ', '.join(f'ROUND(AVG({c}), 2) AS {c}' for c in HISTORY_COLUMNS)
        query = (
            f'SELECT MIN(timestamp) AS timestamp, {averages} FROM metrics '
            "WHERE timestamp >= ? GROUP BY CAST(strftime('%s', timestamp) AS INTEGER) / ? "
            'ORDER BY timestamp ASC'
        )
        params = (cutoff, bucket)
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(query, params).fetchall()
    return bucket, [dict(row) for row in rows]


@app.route('/history')
def history():
    """Return historical metrics from the database, downsampled for long windows."""
    _ensure_metrics_collector()
    minutes = request.args.get('minutes', 60, type=int)
    minutes = min(max(minutes, 1), DB_RETENTION_DAYS * 24 * 60)
    try:
        bucket, rows = fetch_history(minutes)
        return jsonify({'minutes': minutes, 'bucket_seconds': bucket, 'points': rows})
    except sqlite3.Error as e:
        logger.error("Database error fetching history: %s", str(e))
        return jsonify({'error': 'Failed to fetch history'}), 500


def _run_quiet(cmd, timeout=2):
    """Run a command and return stripped stdout, or None if it is missing or fails."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _read_text(path):
    try:
        with open(path, 'r') as f:
            return f.read().replace('\x00', '').strip() or None
    except (OSError, UnicodeDecodeError):
        return None


@functools.lru_cache(maxsize=1)
def get_static_device_info():
    """Device facts that do not change while the process runs (cached)."""
    model = _read_text(JETSON_MODEL_PATH)
    l4t = None
    release = _read_text(NV_TEGRA_RELEASE_PATH)
    if release:
        match = re.search(r'R(\d+)\s*\(release\),\s*REVISION:\s*([\d.]+)', release)
        if match:
            l4t = f'R{match.group(1)}.{match.group(2)}'
    jetpack = None
    if is_jetson():
        jetpack = _run_quiet(['dpkg-query', '-W', '-f=${Version}', 'nvidia-jetpack'])
        if jetpack:
            jetpack = jetpack.split('-')[0].split('+')[0]
    return {
        'model': model or f'{platform.system()} {platform.machine()}',
        'l4t': l4t,
        'jetpack': jetpack,
    }


def get_power_mode():
    """Current nvpmodel power mode name (e.g. '15W'), or None if unavailable."""
    if not is_jetson():
        return None
    output = _run_quiet(['nvpmodel', '-q'])
    if not output:
        return None
    match = re.search(r'NV Power Mode:\s*(.+)', output)
    return match.group(1).strip() if match else None


@app.route('/info')
def info():
    """Device and server configuration shown in the dashboard header."""
    _ensure_metrics_collector()
    return jsonify({
        **get_static_device_info(),
        'hostname': socket.gethostname(),
        'power_mode': get_power_mode(),
        'is_jetson': is_jetson(),
        'collection_interval_sec': METRICS_COLLECTION_INTERVAL_SEC,
        'retention_days': DB_RETENTION_DAYS,
    })

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5005, debug=True) 