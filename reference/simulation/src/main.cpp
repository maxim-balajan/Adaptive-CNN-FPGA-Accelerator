#include <iostream>
#include <chrono>
#include <argparse.hpp>

#include <simulation.h>
#include <onnx_parser.h>
#include <npy_parser.h>

using namespace std;
using namespace ParsingUtil;

template<typename T, typename ACC>
const Matrix<T>& inference(const vector<unique_ptr<Layer<T, ACC>>>& layers, const Matrix<T>& input, uint64_t **latency_us) {
    const Matrix<T> *curr_input = &input;

    int i = 0;
    for (auto& layer : layers) {
        chrono::steady_clock::time_point begin = chrono::steady_clock::now();

        curr_input = &layer.get()->calc(*curr_input);

        chrono::steady_clock::time_point end = chrono::steady_clock::now();

        (*latency_us)[i++] = chrono::duration_cast<chrono::microseconds>(end - begin).count();
    }

    return *curr_input;
}

struct InferenceStats {
    unsigned long latency_us;
    unsigned int correct;
    vector<uint64_t> *latencies_datapoints;
};

template<typename T, typename ACC>
InferenceStats test_inference(const vector<unique_ptr<Layer<T, ACC>>>& layers, const Matrix<T>& input, const Matrix<T>& excepted_output, bool verbose, uint64_t **latencies) {

    *latencies = new uint64_t[layers.size()];

    chrono::steady_clock::time_point begin = chrono::steady_clock::now();

    const Matrix<T>& output = inference(layers, input, latencies);

    chrono::steady_clock::time_point end = chrono::steady_clock::now();

    InferenceStats stats;
    stats.latency_us = chrono::duration_cast<chrono::microseconds>(end - begin).count();
    stats.correct = 0;

    if (verbose) {
        cout << "Expected output " << excepted_output << "\n";
        cout << "Real output " << output << endl;
    }

    for (size_t i = 0; i < output.shape()[0]; i++) {
        bool matched = true;
        for (size_t j = 0; j < output.shape()[1]; j++) {
            if (output[{i,j}] != excepted_output[{i,j}]) {
                matched = false;
                break;
            }
        }

        if (matched) {
            stats.correct++;
        }
    }

    return stats;    
}

struct RunBenchmarkOptions {
    bool verbose;
    int image_count;
    int batching;
    string data_dir;
};

template<typename TargetType, typename AccumulatorType>
int run_benchmark(RunBenchmarkOptions options) {

    auto & [ verbose, image_count, batching, data_dir ] = options;

    cout << "Loading data..." << endl;

    QuantArguments quant_args {
        -1, // scale
        -1  // zero_point
    };
    auto layers = parse_quantized<TargetType, AccumulatorType>(options.data_dir + "/Alexnet_qonnx.onnx", batching, quant_args);
    assert(quant_args.scale != -1);
    assert(quant_args.zero_point != -1);

    Matrix<TargetType> input_data = parse_quantized_matrix<float, TargetType>(options.data_dir + "/export/cifar-10/x_test.npy", quant_args.scale, quant_args.zero_point);
    Matrix<TargetType> output_data = parse_matrix<float, TargetType>(options.data_dir + "/export/cifar-10/y_test.npy");

    assert(input_data.shape()[0] == output_data.shape()[0]);
    if (image_count == -1) {
        image_count = input_data.shape()[0];
    } else {
        if (image_count > input_data.shape()[0]) {
            cerr << "Image count too big!" << endl;
            return 1;
        }
    }

    if (batching > image_count) {
        cerr << "Batching > image count!" << endl;
        return 1;
    }

    if (image_count % batching != 0) {
        cerr << "Image count % batching != 0!" << endl;
        return 1;
    }

    MatrixView<TargetType> input_data_view(input_data, batching);
    MatrixView<TargetType> output_data_view(output_data, batching);
    cout << input_data.shape()[0] <<","<< input_data.shape()[1] <<","<< input_data.shape()[2] << endl;
    cout << "Starting Bachelor Thesis CIFAR-10 Simulation with " << image_count << " images to process (batch_size=" << batching << ")..." << endl;

    vector<uint64_t> latencies_datapoints[layers.size()];

    InferenceStats total_stats {
        .latency_us = 0,
        .correct = 0,
        .latencies_datapoints = latencies_datapoints
    };
    // Print doubles with two subdigits
    std::cout << std::setprecision(2) << std::fixed;

    int i = 0;
    do {
        uint64_t *latencies;
        InferenceStats stats = test_inference<TargetType, AccumulatorType>(layers, input_data_view.get_current(), output_data_view.get_current(), verbose, &latencies);
        total_stats.latency_us += stats.latency_us;
        total_stats.correct += stats.correct;
        for (size_t k = 0; k < layers.size(); k++) {
            total_stats.latencies_datapoints[k].push_back(latencies[k]);
        }

        i++;
        if (!options.verbose) {
            cout << "\r";
        }

        cout << "[" << (((double) (i * batching * 100)) / image_count) << "%] Inference of " << batching << " image";
        if (batching > 1) {
            cout << "s";
        }
        cout << " completed in " << stats.latency_us << "us!";

        cout << " (current accuracy: " << ((100 * ((double) total_stats.correct))/(i * batching)) << "%)";

        if (options.verbose) {
            cout << endl;
        } else {
            cout << flush;
        }
    

        if (i * batching >= image_count) {
            break;
        }
    } while(input_data_view.next() && output_data_view.next());

    cout << endl << "Inference finished!\n";
    cout << "\n";
    cout << "--- Result ---\n";
    // cout << "Accumulator-Type: FPInt24<0>" << endl;
    cout << "Total inference duration: " << ((1.0*total_stats.latency_us)/(1000 * 1000)) << "s\n";
    cout << "Avg inference duration: " << ((1.0*total_stats.latency_us)/image_count) << "us\n";
    for (size_t k = 0; k < layers.size(); k++) {
        double mean = 0;
        for (const uint64_t& e : total_stats.latencies_datapoints[k]) {
            mean += e;
        }
        mean /= image_count;
        double std = 0;
        for (const uint64_t& e : total_stats.latencies_datapoints[k]) {
            std += (e - mean) * (e - mean);
        }
        std = sqrt((1.0 / (image_count - 1)) * std);
        cout << "Avg Latency of Layer " << layers[k].get()->name() << ": Mean: " << mean << "us | STD: " << std << "us\n";
    }
    cout << "Total misses: " << image_count - total_stats.correct << " of " << image_count << " images" << endl;
    cout << "Avg accuracy: " << ((100 * ((double) total_stats.correct))/image_count) << "%" << endl;

    return 0;
}

void print_help() {
    cout << "\n";
    cout << "Usage: simulation [image count] [batching]" << endl;
}

int main(int argc, char* argv[]) {
    argparse::ArgumentParser parser("LeNet-5 Simulator");
    parser.add_argument("-b", "--batching")
        .default_value(1)
        .help("batch size")
        .scan<'i', int>();

    parser.add_argument("-i", "--image-count")
        .default_value(-1)
        .help("amount of images to process")
        .scan<'i', int>();

    const char* train_path = getenv("PRJ_TRAIN_PATH");
    parser.add_argument("-d", "--data-dir")
        .default_value(string(train_path ? train_path : "reference/training"))
        .help("folder containing Alexnet_qonnx.onnx and export/cifar-10");

    parser.add_argument("--verbose")
        .help("increase output verbosity")
        .default_value(false)
        .implicit_value(true);

    try {
        parser.parse_args(argc, argv);
    }
    catch (const std::exception& err) {
        std::cerr << err.what() << std::endl;
        std::cerr << parser;
        return 1;
    }

  
    RunBenchmarkOptions options = {
        .verbose = parser.get<bool>("verbose"),
        .image_count = parser.get<int>("image-count"),
        .batching = parser.get<int>("batching"),
        .data_dir = parser.get<string>("data-dir")
    };

    if (argc == 2 && strcmp(argv[1], "--help") == 0) {
        print_help();
        return 0;
    }

    using TargetType = FPInt8<0>;
    using AccumulatorType = FPInt24<0>;

    run_benchmark<TargetType, AccumulatorType>(options);

    return 0;
}
