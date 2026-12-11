# Jetson Monitor

A real-time web-based monitoring dashboard for Jetson devices. This application provides a comprehensive interface to monitor system resources, performance metrics, and thermal status.

## Features

### System Monitoring
- CPU usage and temperature
- Memory usage and pressure indicators
- Swap space utilization
- Disk space monitoring
- Network throughput (sent/received)
- System uptime tracking

### GPU Monitoring
- GPU utilization
- GPU temperature
- GPU power consumption
- Total system power draw

### Thermal Management
- Real-time thermal status monitoring
- CPU and GPU throttling detection
- Visual indicators for thermal states
- Detailed thermal event reporting

### Memory Management
- Memory pressure scoring
- Swap usage monitoring
- Memory availability tracking
- Visual pressure indicators

### Visualization
- Metrics grouped into Compute, Memory, Power, Network and System sections
- Sparkline trend in each metric card
- Separate charts for utilization, temperature, memory, power and network
- Per-core CPU usage (and frequency on hover)
- Per-rail power readings from tegrastats
- History ranges of 1h, 6h, 24h and 7d, averaged on the server for long ranges
- Outages show as gaps in the charts instead of connecting lines

### Status and Alerts
- Live / Stale / Offline connection badge
- Alert banner and page-title warning when a metric is high or the board is throttling
- Status shown as icon + word (✓ Normal, ▲ Elevated, ⚠ High), not color alone
- Missing data shows as "—" instead of 0; Jetson-only cards are hidden on other machines

### User Interface
- Responsive dark theme
- Device header: model, hostname, JetPack/L4T version and nvpmodel power mode
- Polling pauses while the tab is hidden
- Selected history range and hidden chart series are remembered in the browser
- Chart.js is bundled locally (`static/vendor/`), so the dashboard works offline

## Requirements

- Python 3.6 or higher
- Jetson device with NVIDIA drivers installed
- Required Python packages:
  - Flask 3.0.2
  - psutil 5.9.8
  - nvidia-ml-py3 7.352.0

## Installation

1. Clone this repository:
```bash
git clone <repository-url>
cd jetson-monitor
```

2. Create and activate a virtual environment (recommended):
```bash
python -m venv venv
source venv/bin/activate  # On Linux/macOS
# or
.\venv\Scripts\activate  # On Windows
```

3. Install the required packages:
```bash
pip install -r requirements.txt
```

## Usage

1. Start the monitoring server:
```bash
python app.py
```

2. Open your web browser and navigate to:
```
http://localhost:5005
```

3. The dashboard will automatically start displaying system metrics. It polls at the server's collection interval (5 seconds by default; set `JETSON_MONITOR_COLLECTION_INTERVAL` to change it).

### HTTP endpoints

| Endpoint | Returns |
|---|---|
| `/metrics` | Latest metrics snapshot |
| `/history?minutes=N` | `{minutes, bucket_seconds, points}`: stored samples for the last N minutes, averaged into `bucket_seconds` buckets so a response has at most ~720 points |
| `/info` | Device model, hostname, JetPack/L4T version, power mode, collection interval |

## Features in Detail

### Memory Pressure Monitoring
- Pressure score (0-100) based on:
  - Memory usage (60% weight)
  - Swap usage (30% weight)
  - Available memory (10% weight)
- Status indicators:
  - ✓ Normal (< 30)
  - ▲ Elevated (30-70)
  - ⚠ High (≥ 70)

### Thermal Monitoring
- Real-time thermal status tracking
- CPU and GPU throttling detection
- Status indicators: ✓ Normal, ⚠ Throttled, ? Unknown

### Network Monitoring
- Real-time throughput tracking
- Sent and received data rates
- Historical network usage charts
- Human-readable data units

## Project Structure

```
jetson-monitor/
├── app.py                 # Main application file
├── requirements.txt       # Python dependencies
├── requirements-test.txt  # Test dependencies
├── run_tests.py          # Test runner script
├── Makefile              # Build and test commands
├── pytest.ini           # pytest configuration
├── static/
│   ├── css/
│   │   └── style.css     # Stylesheet
│   ├── js/
│   │   └── monitor.js    # Frontend logic
│   └── vendor/
│       └── chart.umd.min.js  # Chart.js 4.6.3 (bundled for offline use)
├── templates/
│   └── index.html        # Main dashboard template
└── tests/
    ├── __init__.py       # Tests package
    ├── test_app.py       # Unit tests
    ├── test_integration.py # Integration tests
    ├── test_history_info.py # /history, /info and tegrastats parsing tests
    └── README.md         # Test documentation
```

## Notes

- The application requires NVIDIA Management Library (NVML) for GPU monitoring
- Metrics are collected every 5 seconds by a background thread and kept for 7 days
- Memory pressure scoring is weighted to prioritize memory usage and swap utilization
- Thermal monitoring is optimized for Jetson devices but works on other systems

## Testing

The project includes a comprehensive test suite with both unit and integration tests.

### Running Tests

#### Using Make (Recommended)
```bash
# Run all tests
make test

# Run tests with verbose output
make test-verbose

# Run tests with coverage report
make test-coverage

# Run only unit tests
make test-unit

# Run only integration tests
make test-integration
```

#### Using the Test Runner
```bash
# Run all tests
python run_tests.py

# Run with verbose output
python run_tests.py -v

# Run with coverage report
python run_tests.py --coverage
```

#### Using pytest (if installed)
```bash
# Install test dependencies
pip install -r requirements-test.txt

# Run all tests
pytest

# Run with coverage
pytest --cov=app --cov-report=html
```

### Test Coverage

The test suite covers:
- **Unit Tests**: All major functions with mocked dependencies
- **Integration Tests**: Flask application endpoints and JSON responses
- **Error Handling**: Various error conditions and edge cases
- **Platform Compatibility**: Both Jetson and non-Jetson systems

For detailed test documentation, see [tests/README.md](tests/README.md).

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request.

### Development Guidelines

1. **Write Tests**: All new features should include appropriate tests
2. **Run Tests**: Ensure all tests pass before submitting changes
3. **Follow Style**: Use the existing code style and patterns
4. **Documentation**: Update documentation for any new features

## License

MIT License - See LICENSE file for details
