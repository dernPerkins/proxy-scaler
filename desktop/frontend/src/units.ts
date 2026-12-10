// Print lengths. Layout and guide sizes are in mm throughout the app, but
// guide stroke widths are stored and sent in PDF points (1/72 in): the
// server's unit for guide_width_pt / page_guide_width_pt.
export const MM_PER_IN = 25.4;
const PT_PER_IN = 72;

export function ptToMm(pt: number): number {
  return (pt / PT_PER_IN) * MM_PER_IN;
}

export function mmToPt(mm: number): number {
  return (mm / MM_PER_IN) * PT_PER_IN;
}
