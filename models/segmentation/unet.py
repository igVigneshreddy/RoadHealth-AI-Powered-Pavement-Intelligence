import torch
import torch.nn as nn
import torch.nn.functional as F

class DoubleConv(nn.Module):
    """(Conv2d => BatchNorm => ReLU) * 2"""
    def __init__(self, in_channels, out_channels):
        super(DoubleConv, self).__init__()
        self.conv = nn.Sequential(
            nn.Conv2d(in_channels, out_channels, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True),
            nn.Conv2d(out_channels, out_channels, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True)
        )

    def forward(self, x):
        return self.conv(x)

class UNet(nn.Module):
    """
    Custom U-Net Architecture built from scratch in PyTorch for Road Damage Segmentation.
    
    Encoder-Decoder with Skip Connections:
      Input (3, H, W)
      ↓
      Encoder:
        inc   : DoubleConv(3, 32)
        down1 : MaxPool2d(2) + DoubleConv(32, 64)
        down2 : MaxPool2d(2) + DoubleConv(64, 128)
        down3 : MaxPool2d(2) + DoubleConv(128, 256)
      ↓
      Bottleneck:
        down4 : MaxPool2d(2) + DoubleConv(256, 512)
      ↓
      Decoder (with Skip Connections):
        up1   : ConvTranspose2d(512, 256) + Concat(x3) + DoubleConv(512, 256)
        up2   : ConvTranspose2d(256, 128) + Concat(x2) + DoubleConv(256, 128)
        up3   : ConvTranspose2d(128, 64)  + Concat(x1) + DoubleConv(128, 64)
        up4   : ConvTranspose2d(64, 32)   + Concat(x0) + DoubleConv(64, 32)
      ↓
      Output Head:
        outc  : Conv2d(32, num_classes, kernel_size=1)
    """
    def __init__(self, in_channels=3, num_classes=1):
        super(UNet, self).__init__()
        self.in_channels = in_channels
        self.num_classes = num_classes

        # Encoder
        self.inc = DoubleConv(in_channels, 32)
        self.down1 = nn.Sequential(nn.MaxPool2d(2), DoubleConv(32, 64))
        self.down2 = nn.Sequential(nn.MaxPool2d(2), DoubleConv(64, 128))
        self.down3 = nn.Sequential(nn.MaxPool2d(2), DoubleConv(128, 256))
        
        # Bottleneck
        self.down4 = nn.Sequential(nn.MaxPool2d(2), DoubleConv(256, 512))

        # Decoder with skip connections
        self.up1 = nn.ConvTranspose2d(512, 256, kernel_size=2, stride=2)
        self.conv_up1 = DoubleConv(512, 256)

        self.up2 = nn.ConvTranspose2d(256, 128, kernel_size=2, stride=2)
        self.conv_up2 = DoubleConv(256, 128)

        self.up3 = nn.ConvTranspose2d(128, 64, kernel_size=2, stride=2)
        self.conv_up3 = DoubleConv(128, 64)

        self.up4 = nn.ConvTranspose2d(64, 32, kernel_size=2, stride=2)
        self.conv_up4 = DoubleConv(64, 32)

        # 1x1 Final output convolution
        self.outc = nn.Conv2d(32, num_classes, kernel_size=1)

    def forward(self, x):
        # Encoder passes
        x0 = self.inc(x)         # 32 channels
        x1 = self.down1(x0)      # 64 channels
        x2 = self.down2(x1)      # 128 channels
        x3 = self.down3(x2)      # 256 channels
        
        # Bottleneck
        xb = self.down4(x3)      # 512 channels

        # Decoder passes with skip connections
        u1 = self.up1(xb)
        # Pad if needed due to odd spatial dimensions
        diffY = x3.size()[2] - u1.size()[2]
        diffX = x3.size()[3] - u1.size()[3]
        u1 = F.pad(u1, [diffX // 2, diffX - diffX // 2, diffY // 2, diffY - diffY // 2])
        d1 = self.conv_up1(torch.cat([x3, u1], dim=1))

        u2 = self.up2(d1)
        diffY = x2.size()[2] - u2.size()[2]
        diffX = x2.size()[3] - u2.size()[3]
        u2 = F.pad(u2, [diffX // 2, diffX - diffX // 2, diffY // 2, diffY - diffY // 2])
        d2 = self.conv_up2(torch.cat([x2, u2], dim=1))

        u3 = self.up3(d2)
        diffY = x1.size()[2] - u3.size()[2]
        diffX = x1.size()[3] - u3.size()[3]
        u3 = F.pad(u3, [diffX // 2, diffX - diffX // 2, diffY // 2, diffY - diffY // 2])
        d3 = self.conv_up3(torch.cat([x1, u3], dim=1))

        u4 = self.up4(d3)
        diffY = x0.size()[2] - u4.size()[2]
        diffX = x0.size()[3] - u4.size()[3]
        u4 = F.pad(u4, [diffX // 2, diffX - diffX // 2, diffY // 2, diffY - diffY // 2])
        d4 = self.conv_up4(torch.cat([x0, u4], dim=1))

        logits = self.outc(d4)
        return logits

    def predict_mask(self, x, threshold=0.5):
        self.eval()
        with torch.no_grad():
            logits = self.forward(x)
            probs = torch.sigmoid(logits)
            mask = (probs > threshold).float()
        return probs, mask

if __name__ == "__main__":
    unet = UNet(in_channels=3, num_classes=1)
    dummy_img = torch.randn(2, 3, 256, 256)
    out = unet(dummy_img)
    print("Custom U-Net instantiated successfully!")
    print(f"Input shape : {dummy_img.shape}")
    print(f"Output shape: {out.shape}")
    total_params = sum(p.numel() for p in unet.parameters() if p.requires_grad)
    print(f"Trainable parameters: {total_params:,}")
