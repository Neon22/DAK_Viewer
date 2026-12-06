# DAK Viewer

Opens DAK stp and pat files and converts to png for use in programs such as AYAB.

The core code is in python. There is a web app (hosted on pages) tyhat allows you to examine some sample files, or upload an entire directory of pat or stp files for examination.
 - https://neon22.github.io/DAK_Viewer/

Examining the files includes a full breakdown of their contents.
extracted is:
 * color pattern
 * color palette
 * stitch pattern
 * stitch types

Export is available in several formats:
 - png (indexed color)
 - json
 - as a Japanese knitting chart

This code has been contributed to:
 - https://github.com/t0mpr1c3/DAKimport as a PR

 The only modules imported are struct and zlib. zlib is used to create the png files.

 Information about the data obfuscation method employed in the stp files is in a separate markdown file
  - Encryption obfuscation.md
  
### Usage
There is now a single primary public method:
 * `read_pat_file` which takes a pat or stp file and returns an image
 * `parse_pat_file` can be used if the file is already loaded into a bytearray

Saving the image is handled by:
 * newimage.save_indexed_png("foo.png", palette_mode="minimal", top_down=True)
 * where "minimal" packs the colors into the smallest Indexed color png file
 * and "original" uses the 71 DAK entry palette and maintains the indexing.

Python code (included in __main__) shows how to use it.

``` python
newimage = read_pat_file(path="./testdata/072.pat")
# newimage = read_pat_file(path="./testdata/Synthetic.stp")
print(newimage)
print("width, height:", newimage.width, newimage.height)
print("color indices:",newimage.used_colors())
for line in newimage.color_pattern:
	print(line)
for y,row in enumerate(newimage.stitch_cells()):
	line = f"{y}: "
	for cell in row:
		line+= f"{cell.display_name} "
	print(line)
# print(newimage.stitch_cells())
print(newimage.stitch_cells()[0][0], newimage.stitch_cells()[0][0].display_name)
newimage.save_indexed_png("foo.png", palette_mode="minimal", top_down=True)  # "original" = 71 entries
```
