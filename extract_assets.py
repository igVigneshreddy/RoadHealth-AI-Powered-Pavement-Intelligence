import docx, os

doc = docx.Document(r'C:\Users\vigne\Downloads\Capstone_patent_cse339.docx')
out_dir = r'C:\Users\vigne\Desktop\capstone\extracted_images'
os.makedirs(out_dir, exist_ok=True)

# Map inventor signature images
# Table 0 to 5 in Capstone_patent_cse339.docx
sig_paths = []
for i in range(6):
    tbl = doc.tables[i]
    cell = tbl.rows[5].cells[1]
    drawings = cell._tc.xpath('.//w:drawing')
    print(f'Table {i} ({tbl.rows[0].cells[1].text.strip()}): drawings={len(drawings)}')
    for d in drawings:
        blips = d.xpath('.//a:blip/@r:embed')
        for blip in blips:
            part = doc.part.related_parts[blip]
            ext = part.content_type.split('/')[-1]
            img_path = os.path.join(out_dir, f'sig_inv_{i}.{ext}')
            with open(img_path, 'wb') as f:
                f.write(part.blob)
            print(f'  Saved signature: {img_path} ({len(part.blob)} bytes)')
            sig_paths.append(img_path)

# Extract Fig 1 and Fig 2
fig_paths = []
for p_idx, p in enumerate(doc.paragraphs):
    drawings = p._p.xpath('.//w:drawing')
    if drawings:
        for d in drawings:
            blips = d.xpath('.//a:blip/@r:embed')
            for blip in blips:
                part = doc.part.related_parts[blip]
                ext = part.content_type.split('/')[-1]
                fig_path = os.path.join(out_dir, f'fig_p{p_idx}.{ext}')
                with open(fig_path, 'wb') as f:
                    f.write(part.blob)
                print(f'  Saved figure from P{p_idx}: {fig_path} ({len(part.blob)} bytes)')
                fig_paths.append(fig_path)
