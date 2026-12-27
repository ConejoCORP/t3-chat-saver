# Dessine icone.png et icone.ico : une pile de messages.
Add-Type -AssemblyName System.Drawing
$racine = Split-Path $PSScriptRoot
function New-Rond($x, $y, $l, $h, $r, [switch]$HautSeul) {
  $p = New-Object Drawing.Drawing2D.GraphicsPath
  $p.AddArc($x, $y, 2*$r, 2*$r, 180, 90); $p.AddArc($x+$l-2*$r, $y, 2*$r, 2*$r, 270, 90)
  if ($HautSeul) { $p.AddLine($x+$l, $y+$h, $x, $y+$h) }
  else { $p.AddArc($x+$l-2*$r, $y+$h-2*$r, 2*$r, 2*$r, 0, 90); $p.AddArc($x, $y+$h-2*$r, 2*$r, 2*$r, 90, 90) }
  $p.CloseFigure(); $p
}
function New-Couleur($hex) { New-Object Drawing.SolidBrush ([Drawing.ColorTranslator]::FromHtml($hex)) }
function New-Image($t) {
  $b = New-Object Drawing.Bitmap $t, $t
  $g = [Drawing.Graphics]::FromImage($b)
  $g.SmoothingMode = 'AntiAlias'; $g.PixelOffsetMode = 'HighQuality'; $g.ScaleTransform($t/256, $t/256)
  $cadre = New-Rond 5 5 246 246 58
  $g.FillPath((New-Couleur '#000000'), $cadre)
  $g.DrawPath((New-Object Drawing.Pen ([Drawing.ColorTranslator]::FromHtml('#4a4b50')), 5), $cadre)
  # En tout petit, le dessin prend plus de place pour rester lisible.
  $e = if ($t -le 24) { 1.0 } else { 0.84 }
  $g.TranslateTransform(128 - 128*$e, 128 - 128*$e); $g.ScaleTransform($e, $e)
  $g.FillPath((New-Couleur '#6f7178'), (New-Rond 62 38 132 16 15.9 -HautSeul))
  $g.FillPath((New-Couleur '#a4a6ad'), (New-Rond 46 66 164 16 15.9 -HautSeul))
  $clair = New-Object Drawing.Drawing2D.LinearGradientBrush (New-Object Drawing.Point 0,93), (New-Object Drawing.Point 0,224), ([Drawing.Color]::White), ([Drawing.ColorTranslator]::FromHtml('#b9bbc2'))
  $bulle = New-Rond 34 94 188 96 18
  $bulle.FillMode = 'Winding'
  $bulle.AddPolygon([Drawing.PointF[]]@((New-Object Drawing.PointF 86,180), (New-Object Drawing.PointF 136,180), (New-Object Drawing.PointF 124,190), (New-Object Drawing.PointF 86,222)))
  $g.FillPath($clair, $bulle)
  $g.Dispose()
  $m = New-Object IO.MemoryStream; $b.Save($m, [Drawing.Imaging.ImageFormat]::Png); $b.Dispose(); ,$m.ToArray()
}
$tailles = 256, 64, 48, 32, 24, 20, 16
$images = @{}; foreach ($t in $tailles) { $images[$t] = New-Image $t }
[IO.File]::WriteAllBytes("$racine\icone.png", $images[256])
$f = [IO.File]::Create("$racine\icone.ico"); $w = New-Object IO.BinaryWriter $f
$w.Write([uint16]0); $w.Write([uint16]1); $w.Write([uint16]$tailles.Count)
$pos = 6 + 16 * $tailles.Count
foreach ($t in $tailles) {
  $w.Write([byte]($t % 256)); $w.Write([byte]($t % 256)); $w.Write([uint16]0); $w.Write([uint16]1); $w.Write([uint16]32)
  $w.Write([uint32]$images[$t].Length); $w.Write([uint32]$pos); $pos += $images[$t].Length
}
foreach ($t in $tailles) { $w.Write([byte[]]$images[$t]) }
$w.Close()
