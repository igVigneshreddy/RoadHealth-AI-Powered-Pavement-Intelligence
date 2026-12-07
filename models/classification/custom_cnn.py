import torch
import torch.nn as nn
import torch.nn.functional as F

DEFECT_CLASS_NAMES = [
    "Longitudinal Crack",
    "Transverse Crack",
    "Alligator Crack",
    "Pothole",
]


def load_rgb_weights_into_rgbd(model: nn.Module, state_dict: dict, first_conv_key: str) -> None:
    """
    Backward-compatible loader: if `model` has `in_channels=4` (RGB + Plane_Residual)
    and `state_dict` comes from an older 3-channel RGB checkpoint, copy RGB weights into
    channels 0..2 and zero-initialize channel 3 so initial predictions match the 3ch model.
    """
    dst_state = model.state_dict()
    patched = dict(state_dict)
    if first_conv_key in patched and first_conv_key in dst_state:
        src_w = patched[first_conv_key]
        dst_w = dst_state[first_conv_key]
        if src_w.ndim == 4 and dst_w.ndim == 4 and src_w.shape[1] == 3 and dst_w.shape[1] == 4:
            new_w = torch.zeros_like(dst_w)
            new_w[:, :3, :, :] = src_w
            patched[first_conv_key] = new_w
    model.load_state_dict(patched, strict=False)


class CustomRoadCNN(nn.Module):
    """
    Custom Convolutional Neural Network built from scratch in PyTorch for
    Road Image Suitability (Usable road vs Unsuitable / Blurry / Non-road).

    Architecture (Pure Custom CNN, no pretrained black box):
      Input (3, H, W)
      -> Conv Block 1: Conv2d(3, 32, 3) + BatchNorm2d + ReLU + MaxPool2d(2)
      -> Conv Block 2: Conv2d(32, 64, 3) + BatchNorm2d + ReLU + MaxPool2d(2)
      -> Conv Block 3: Conv2d(64, 128, 3) + BatchNorm2d + ReLU + MaxPool2d(2)
      -> Conv Block 4: Conv2d(128, 256, 3) + BatchNorm2d + ReLU + MaxPool2d(2)
      -> Global Average Pooling (AdaptiveAvgPool2d(1, 1))
      -> Dropout(0.4)
      -> Dense Linear Layer (256 -> num_classes)
    """
    def __init__(self, num_classes=2, in_channels=3):
        super(CustomRoadCNN, self).__init__()

        self.conv1 = nn.Conv2d(in_channels, 32, kernel_size=3, stride=1, padding=1)
        self.bn1 = nn.BatchNorm2d(32)
        self.relu1 = nn.ReLU(inplace=True)
        self.pool1 = nn.MaxPool2d(kernel_size=2, stride=2)

        self.conv2 = nn.Conv2d(32, 64, kernel_size=3, stride=1, padding=1)
        self.bn2 = nn.BatchNorm2d(64)
        self.relu2 = nn.ReLU(inplace=True)
        self.pool2 = nn.MaxPool2d(kernel_size=2, stride=2)

        self.conv3 = nn.Conv2d(64, 128, kernel_size=3, stride=1, padding=1)
        self.bn3 = nn.BatchNorm2d(128)
        self.relu3 = nn.ReLU(inplace=True)
        self.pool3 = nn.MaxPool2d(kernel_size=2, stride=2)

        self.conv4 = nn.Conv2d(128, 256, kernel_size=3, stride=1, padding=1)
        self.bn4 = nn.BatchNorm2d(256)
        self.relu4 = nn.ReLU(inplace=True)
        self.pool4 = nn.MaxPool2d(kernel_size=2, stride=2)

        self.gap = nn.AdaptiveAvgPool2d((1, 1))
        self.dropout = nn.Dropout(p=0.4)
        self.fc = nn.Linear(256, num_classes)

    def forward(self, x):
        x = self.pool1(self.relu1(self.bn1(self.conv1(x))))
        x = self.pool2(self.relu2(self.bn2(self.conv2(x))))
        x = self.pool3(self.relu3(self.bn3(self.conv3(x))))
        x = self.pool4(self.relu4(self.bn4(self.conv4(x))))

        x = self.gap(x)
        x = torch.flatten(x, 1)
        x = self.dropout(x)
        logits = self.fc(x)
        return logits

    def predict_proba(self, x):
        self.eval()
        with torch.no_grad():
            logits = self.forward(x)
            probs = F.softmax(logits, dim=1)
        return probs

    def load_compatible_checkpoint(self, state_dict: dict) -> None:
        """Load either 3-channel RGB or 4-channel RGB-D weights seamlessly."""
        load_rgb_weights_into_rgbd(self, state_dict, first_conv_key="conv1.weight")


class ResidualSEBlock(nn.Module):
    """Fast Custom Depthwise-Separable Residual Block with Squeeze-and-Excitation attention."""
    def __init__(self, in_ch, out_ch):
        super().__init__()
        self.conv1 = nn.Sequential(
            nn.Conv2d(in_ch, in_ch, kernel_size=3, padding=1, groups=in_ch, bias=False),
            nn.Conv2d(in_ch, out_ch, kernel_size=1, bias=False),
            nn.BatchNorm2d(out_ch),
            nn.ReLU(inplace=True),
        )
        self.conv2 = nn.Sequential(
            nn.Conv2d(out_ch, out_ch, kernel_size=3, padding=1, groups=out_ch, bias=False),
            nn.Conv2d(out_ch, out_ch, kernel_size=1, bias=False),
            nn.BatchNorm2d(out_ch),
        )
        self.act = nn.ReLU(inplace=True)

        self.shortcut = (
            nn.Sequential(
                nn.Conv2d(in_ch, out_ch, kernel_size=1, bias=False),
                nn.BatchNorm2d(out_ch),
            )
            if in_ch != out_ch
            else nn.Identity()
        )

        se_hidden = max(8, out_ch // 4)
        self.se = nn.Sequential(
            nn.AdaptiveAvgPool2d(1),
            nn.Conv2d(out_ch, se_hidden, kernel_size=1),
            nn.ReLU(inplace=True),
            nn.Conv2d(se_hidden, out_ch, kernel_size=1),
            nn.Sigmoid(),
        )
        self.pool = nn.MaxPool2d(kernel_size=2, stride=2)

    def forward(self, x):
        identity = self.shortcut(x)
        out = self.conv1(x)
        out = self.conv2(out)
        out = out * self.se(out)
        out = self.act(out + identity)
        return self.pool(out)


class CustomRoadDefectCNN(nn.Module):
    """
    Custom Multi-Label Road Damage CNN built from scratch in PyTorch.
    Trained on 10,000+ labeled road images to detect presence of:
      0: Longitudinal Crack
      1: Transverse Crack
      2: Alligator Crack
      3: Pothole

    Uses stem conv + 4 Depthwise-Separable Residual-SE blocks + dual GAP/GMP pooling.
    """
    def __init__(self, num_classes=4, in_channels=3):
        super().__init__()
        self.stem = nn.Sequential(
            nn.Conv2d(in_channels, 24, kernel_size=3, stride=2, padding=1, bias=False),
            nn.BatchNorm2d(24),
            nn.ReLU(inplace=True),
        )
        self.block1 = ResidualSEBlock(24, 48)
        self.block2 = ResidualSEBlock(48, 96)
        self.block3 = ResidualSEBlock(96, 160)
        self.block4 = ResidualSEBlock(160, 224)

        self.gap = nn.AdaptiveAvgPool2d((1, 1))
        self.gmp = nn.AdaptiveMaxPool2d((1, 1))

        self.head = nn.Sequential(
            nn.Dropout(p=0.30),
            nn.Linear(224 * 2, 128),
            nn.BatchNorm1d(128),
            nn.ReLU(inplace=True),
            nn.Dropout(p=0.20),
            nn.Linear(128, num_classes),
        )

    def forward(self, x):
        x = self.stem(x)
        x = self.block1(x)
        x = self.block2(x)
        x = self.block3(x)
        x = self.block4(x)

        feat_avg = torch.flatten(self.gap(x), 1)
        feat_max = torch.flatten(self.gmp(x), 1)
        feat = torch.cat([feat_avg, feat_max], dim=1)
        return self.head(feat)

    def predict_proba(self, x):
        self.eval()
        with torch.no_grad():
            return torch.sigmoid(self.forward(x))

    def load_compatible_checkpoint(self, state_dict: dict) -> None:
        """Load either 3-channel RGB or 4-channel RGB-D weights seamlessly."""
        load_rgb_weights_into_rgbd(self, state_dict, first_conv_key="stem.0.weight")


if __name__ == "__main__":
    m1 = CustomRoadCNN(num_classes=2)
    m2 = CustomRoadDefectCNN(num_classes=4)
    dummy = torch.randn(2, 3, 160, 160)
    print("CustomRoadCNN params      :", f"{sum(p.numel() for p in m1.parameters()):,}", "out:", m1(dummy).shape)
    print("CustomRoadDefectCNN params:", f"{sum(p.numel() for p in m2.parameters()):,}", "out:", m2(dummy).shape)
