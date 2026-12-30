import sys, os
from pathlib import Path

from torch import nn
import torch
import torchvision
import torchvision.transforms as transforms
from torchvision.datasets import CIFAR10
from torch.utils.data import DataLoader
import torch.multiprocessing as mp

import onnx

import brevitas.nn as qnn
import brevitas.onnx as bo
from brevitas.core.quant import QuantType
from brevitas.inject.enum import FloatToIntImplType
import torch.nn.functional as F

from PerInputChanClampedConv2d import PerInChanClampedQuantConv2d
from brevitas.quant import Int8WeightPerTensorFixedPoint, Int8ActPerTensorFixedPoint, Int8BiasPerTensorFloatInternalScaling, Int8BiasPerTensorFixedPointInternalScaling

import numpy as np

import argparse
import time

class Int8ActTruncated(Int8ActPerTensorFixedPoint):
    """Truncates the output of a layer instead of rounding it, because the hardware only shifts to the right"""
    float_to_int_impl_type = FloatToIntImplType.FLOOR


class QuantAlexNet(nn.Module):
    
    def __init__(self, groups: bool):
        super(QuantAlexNet, self).__init__()

        self.groups = groups

        self.features_groups = nn.Sequential(
            qnn.QuantIdentity(act_quant=Int8ActPerTensorFixedPoint, bit_width=8, return_quant_tensor=True),
            PerInChanClampedQuantConv2d(3, 96, 11, stride=4, groups=1),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            nn.MaxPool2d(3, 2),

            PerInChanClampedQuantConv2d(96, 256, 5, padding=2, groups=12),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            nn.MaxPool2d(3, 2),
    
            PerInChanClampedQuantConv2d(256, 384, 3, padding=1, bias=False, groups=16),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            
            PerInChanClampedQuantConv2d(384, 384, 3, padding=1, bias=False, groups=16),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            
            PerInChanClampedQuantConv2d(384, 256, 3, padding=1, bias=False, groups=16),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            nn.MaxPool2d(3, 2)  
        )

        self.features = nn.Sequential(
            qnn.QuantIdentity(act_quant=Int8ActPerTensorFixedPoint, bit_width=8, return_quant_tensor=True),
            qnn.QuantConv2d(3, 96, 11, 4, weight_quant=Int8WeightPerTensorFixedPoint, bias=False, weight_bit_width=8),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            nn.MaxPool2d(3, 2),
            
            qnn.QuantConv2d(96, 256, 5, 1, 2, weight_quant=Int8WeightPerTensorFixedPoint, bias=False, weight_bit_width=8),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            nn.MaxPool2d(3, 2),

            qnn.QuantConv2d(256, 384, 3, 1, 1, weight_quant=Int8WeightPerTensorFixedPoint, bias=False, weight_bit_width=8),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            
            qnn.QuantConv2d(384, 384, 3, 1, 1, weight_quant=Int8WeightPerTensorFixedPoint, bias=False, weight_bit_width=8),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            
            qnn.QuantConv2d(384, 256, 3, 1, 1, weight_quant=Int8WeightPerTensorFixedPoint, bias=False, weight_bit_width=8),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            nn.MaxPool2d(3, 2)  
        )

        self.classifier = nn.Sequential(
            nn.Dropout(),
            qnn.QuantLinear(256 * 6 * 6, 4096, bias=False, weight_quant=Int8WeightPerTensorFixedPoint, weight_bit_width=8),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            nn.Dropout(),
            qnn.QuantLinear(4096, 4096, bias=False, weight_quant=Int8WeightPerTensorFixedPoint, weight_bit_width=8),
            qnn.QuantReLU(act_quant=Int8ActTruncated, bit_width=8, return_quant_tensor=True),
            qnn.QuantLinear(4096, 1000, output_quant=Int8ActTruncated, bias=False, weight_quant=Int8WeightPerTensorFixedPoint, weight_bit_width=8),
        )
        
    def forward(self, x):
        out = self.features(x) if not self.groups else self.features_groups(x)
        out = torch.flatten(out, 1)
        out = self.classifier(out)
        return out
    

def parse_arguments():
    parser = argparse.ArgumentParser()
    parser.add_argument("--groups", "-g", help="If given, the grouping of Input Channel will be done", action="store_true")
    parser.add_argument("--train", "-t", help="If explicitly given, the training phase will be executed",
                    action="store_true")
    parser.add_argument("--infer", "-i", help="If explicitly given, the inference phase will be executed",
                    action="store_true")
    parser.add_argument("--export", help="If explicitly given, the dataset will be exported",
                    action="store_true")    
    parser.add_argument("--batch", "-b", help="The BATCH_SIZE used for the training phase",
                    default=25)
    parser.add_argument("--epochs", "-e", help="The amount of EPOCHS used for the training phase",
                    default=80)
    parser.add_argument("--output", "-o", help="The location in which the model is stored in",
                    default=f"{os.environ['PRJ_TRAIN_PATH']}/Alexnet_qonnx.onnx")
    parser.add_argument("--gpu", help="If explicitly given, training and inference run on the GPU",
                    action="store_true")
    args = parser.parse_args()
    
    return args


def get_data(args):
    transform = transforms.Compose([
        transforms.Resize((227, 227)),  # Resize images to 227x227
        transforms.ToTensor(),  # Convert images to PyTorch tensors
        transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),  # Normalize
    ])

    # Load the CIFAR-10 dataset
    training_set = CIFAR10(root=f"{os.environ['PRJ_TRAIN_PATH']}/data", train=True, transform=transform, download=True)
    validation_set = CIFAR10(root=f"{os.environ['PRJ_TRAIN_PATH']}/data", train=False, transform=transform, download=True)

    # Create data loaders
    training_loader = DataLoader(training_set, batch_size=int(args.batch), shuffle=True, num_workers=4 if args.gpu else 0)
    validation_loader = DataLoader(validation_set, batch_size=int(args.batch), shuffle=False, num_workers=4 if args.gpu else 0)

    # Report split sizes
    print('Training set has {} instances'.format(len(training_set)))
    print('Validation set has {} instances'.format(len(validation_set))) 

    return (training_set, validation_set, training_loader, validation_loader)



def train(model, args, training_loader, validation_loader):
    loss_fn = nn.CrossEntropyLoss()
    optimizer = torch.optim.SGD(model.parameters(), lr=0.001)

    use_gpu = args.gpu

    def train_one_epoch(epoch_index, training_loader, use_gpu):
        running_loss = 0.
        last_loss = 0.

        # Here, we use enumerate(training_loader) instead of
        # iter(training_loader) so that we can track the batch
        # index and do some intra-epoch reporting
        for i, data in enumerate(training_loader):
            # Every data instance is an input + label pair
            inputs, labels = data
            inputs = inputs.to("cuda:0" if use_gpu else "cpu")
            labels = labels.to("cuda:0" if use_gpu else "cpu")

            # Zero your gradients for every batch!
            optimizer.zero_grad()

            # Make predictions for this batch
            outputs = model(inputs)

            # Compute the loss and its gradients
            loss = loss_fn(outputs, labels)
            loss.backward()

            # Adjust learning weights
            optimizer.step()

            # Gather data and report
            running_loss += loss.item()
            last_loss = running_loss / 1 # loss per batch
            print('  batch {} loss: {}'.format(i + 1, last_loss))
            running_loss = 0.
            
            del inputs
            del labels

        return last_loss

    epoch_number = 0
    best_vloss = 1_000_000.

    print("Start training of", args.epochs, "EPOCHS (batch_size=", args.batch, ")")

    for epoch in range(int(args.epochs)):
        print('EPOCH {}:'.format(epoch_number + 1))

        # Make sure gradient tracking is on, and do a pass over the data
        model.train(True)
        avg_loss = train_one_epoch(epoch_number, training_loader, use_gpu)


        running_vloss = 0.0
        # Set the model to evaluation mode, disabling dropout and using population
        # statistics for batch normalization.
        model.eval()

        # Disable gradient computation and reduce memory consumption.
        with torch.no_grad():
            for i, vdata in enumerate(validation_loader):
                vinputs, vlabels = vdata
                voutputs = model(vinputs.to("cuda:0" if use_gpu else "cpu"))
                vloss = loss_fn(voutputs, vlabels.to("cuda:0" if use_gpu else "cpu"))
                running_vloss += vloss

                del voutputs
                del vlabels

        avg_vloss = running_vloss / (i + 1)
        print('LOSS train {} valid {}'.format(avg_loss, avg_vloss))

        # Track best performance, and save the model's state
        if avg_vloss < best_vloss:
            best_vloss = avg_vloss
            os.makedirs(f"{os.environ['PRJ_TRAIN_PATH']}/runs", exist_ok=True)
            torch.save(model.state_dict(), f"{os.environ['PRJ_TRAIN_PATH']}/runs/best.pt")

        epoch_number += 1

def inference(model, args, validation_loader, batch_amount):
    use_gpu = args.gpu
    latency = 0.0

    total_correct = 0
    total_samples = 0

    torch.cuda.empty_cache()
    import gc
    gc.collect()

    n = batch_amount % len(validation_loader)
    print("Start Inference of", n+1, "batches (batch_size=", args.batch, ")")
    for (i, (images, labels)) in enumerate(validation_loader):
        if i > n:
            break
        # Move the data to the device (CPU or GPU)
        start = time.perf_counter_ns()
        # Forward pass
        outputs = model(images.to("cuda:0" if use_gpu else "cpu"))
        end = time.perf_counter_ns()
        
        latency = float(end - start) / 1000
        _, predicted = torch.max(outputs, 1)

        # Update the running total of correct predictions and samples
        total_correct += (predicted == labels.to("cuda:0" if use_gpu else "cpu")).sum().item()
        total_samples += labels.size(0)

        del outputs
        del predicted
        del labels

    print("total latency", latency)

    # Calculate the accuracy for this epoch
    accuracy = 100 * total_correct / total_samples
    print(f'Accuracy = {accuracy:.2f}%')
    print("Total misses: " + str(total_samples - total_correct) + " of " + str(total_samples))
 
 
def export_model(model, args):
    try:
        return bo.export_qonnx(model, args=torch.randn(1, 3, 227, 227).to('cuda:0' if args.gpu else 'cpu'), export_path=args.output, opset_version=13)
    except Exception:
        out = ""
        while (not os.path.isfile):
            print("Directory given is not a file path!")
            out = input("Input new output path")
        return bo.export_qonnx(model, args=torch.randn(1, 3, 227, 227).to('cuda:0' if args.gpu else 'cpu'), export_path=out, opset_version=13)



def export_datasets(training_set, validation_set):
    x_val = []
    y_val = []

    x_train = []
    y_train = []

    for (i, (x, y)) in enumerate(validation_set):
        if i >= 1000:
            break
        x_val.append(x.detach().numpy())
        tmp = np.full(shape=(1000, ), fill_value=0)
        tmp[y] = 1
        y_val.append(tmp)


    # create path for dataset if it does not exist already
    Path(f"{os.environ['PRJ_TRAIN_PATH']}/export/cifar-10").mkdir(parents=True, exist_ok=True)

    np.save(f"{os.environ['PRJ_TRAIN_PATH']}/export/cifar-10/x_test.npy", np.array(x_val, dtype=np.float32))
    np.save(f"{os.environ['PRJ_TRAIN_PATH']}/export/cifar-10/y_test.npy", np.array(y_val, dtype=np.float32))

    del x_val
    del y_val

    for (i, (x, y)) in enumerate(training_set):
        if i >= 1000:
            break
        x_train.append(x.detach().numpy())
        tmp = np.full(shape=(1000, ), fill_value=0)
        tmp[y] = 1
        y_train.append(tmp)

    np.save(f"{os.environ['PRJ_TRAIN_PATH']}/export/cifar-10/x_train.npy", np.array(x_train, dtype=np.float32))
    np.save(f"{os.environ['PRJ_TRAIN_PATH']}/export/cifar-10/y_train.npy", np.array(y_train, dtype=np.float32))


def main():
    args = parse_arguments()

    #torch.backends.cudnn.benchmark = False

    #import gc
    #gc.collect()
    torch.cuda.empty_cache()

    #print(torch.cuda.memory_summary(device=0, abbreviated=False))


    model = QuantAlexNet(args.groups)

    use_gpu = args.gpu
    if use_gpu:
        model = model.cuda()
        print("USE GPU")
    else:
        print("USE CPU")

    (training_set, validation_set, training_loader, validation_loader) = get_data(args)
    
    if args.export:
        export_datasets(training_set, validation_set)

    if args.train:
        train(model, args, training_loader, validation_loader)
        export_model(model, args)

    del training_loader

    if args.infer:
        # model export does not work, because this operation is not implemented for quantized models...
        #model = model if args.train or (not args.train and not args.infer) else ConvertModel(onnx.load(args.output)).cuda()
        inference(model, args, validation_loader, -1)
        inference(model, args, validation_loader, 39)

if __name__ == "__main__":
    try:
        p = mp.Process(target=main)
        p.start()
        p.join()
    except Exception as e:
        print("ERROR OCCURED:")
        print(e)
        sys.exit(1)

#prj_train -t -i -e 50 -b 20 -o Alex_test.onnx
