#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#import <PDFKit/PDFKit.h>
#import <Vision/Vision.h>

static NSString *Normalize(NSString *text) {
  if (text == nil) {
    return @"";
  }
  NSString *normalized = [text stringByReplacingOccurrencesOfString:@"\r" withString:@"\n"];
  NSRegularExpression *regex = [NSRegularExpression regularExpressionWithPattern:@"\n{3,}" options:0 error:nil];
  normalized = [regex stringByReplacingMatchesInString:normalized options:0 range:NSMakeRange(0, normalized.length) withTemplate:@"\n\n"];
  return [normalized stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
}

static NSArray<NSDictionary *> *ExtractEmbeddedText(PDFDocument *document) {
  NSMutableArray<NSDictionary *> *pages = [NSMutableArray array];
  for (NSInteger index = 0; index < document.pageCount; index++) {
    PDFPage *page = [document pageAtIndex:index];
    if (!page) {
      continue;
    }
    NSString *text = Normalize(page.string);
    if (text.length > 0) {
      [pages addObject:@{@"page": @(index + 1), @"text": text, @"source": @"embedded"}];
    }
  }
  return pages;
}

static CGImageRef PageImage(PDFPage *page) {
  NSImage *thumbnail = [page thumbnailOfSize:NSMakeSize(1800, 2400) forBox:kPDFDisplayBoxMediaBox];
  if (!thumbnail) {
    return nil;
  }
  NSRect proposed = NSMakeRect(0, 0, thumbnail.size.width, thumbnail.size.height);
  CGImageRef image = [thumbnail CGImageForProposedRect:&proposed context:nil hints:nil];
  return image ? CGImageCreateCopy(image) : nil;
}

static NSArray<NSString *> *RecognitionLanguages(VNRecognizeTextRequest *request) {
  NSError *error = nil;
  NSArray<NSString *> *supported =
      [VNRecognizeTextRequest supportedRecognitionLanguagesForTextRecognitionLevel:VNRequestTextRecognitionLevelAccurate
                                                                           revision:request.revision
                                                                              error:&error];
  if (supported.count == 0 || error) {
    return @[ @"en-US" ];
  }

  NSArray<NSString *> *preferred = @[
    @"mk-MK", @"el-GR", @"el", @"sq-AL", @"sr-Cyrl", @"bg-BG", @"ru-RU", @"uk-UA", @"en-US", @"de-DE", @"es-ES", @"fr-FR", @"it-IT"
  ];
  NSMutableArray<NSString *> *selected = [NSMutableArray array];
  for (NSString *language in preferred) {
    if ([supported containsObject:language]) {
      [selected addObject:language];
    }
  }
  if (selected.count == 0) {
    [selected addObject:supported.firstObject];
  }
  return selected;
}

static NSString *Recognize(CGImageRef image) {
  if (!image) {
    return @"";
  }
  VNRecognizeTextRequest *request = [[VNRecognizeTextRequest alloc] init];
  request.recognitionLevel = VNRequestTextRecognitionLevelAccurate;
  request.usesLanguageCorrection = YES;
  NSArray<NSString *> *langs = RecognitionLanguages(request);
  if (langs.count > 0) {
    request.recognitionLanguages = langs;
  }
  if ([request respondsToSelector:@selector(setAutomaticallyDetectsLanguage:)]) {
    request.automaticallyDetectsLanguage = YES;
  }
  request.minimumTextHeight = 0.003;

  NSError *error = nil;
  VNImageRequestHandler *handler = [[VNImageRequestHandler alloc] initWithCGImage:image options:@{}];
  if (![handler performRequests:@[request] error:&error]) {
    if (error.localizedDescription.length > 0) {
      fprintf(stderr, "vision-error: %s\n", error.localizedDescription.UTF8String);
    }
    return @"";
  }

  NSMutableArray<NSString *> *lines = [NSMutableArray array];
  for (VNRecognizedTextObservation *observation in request.results) {
    VNRecognizedText *candidate = [[observation topCandidates:1] firstObject];
    if (candidate.string.length > 0) {
      [lines addObject:candidate.string];
    }
  }
  return Normalize([lines componentsJoinedByString:@"\n"]);
}

static NSDictionary *OCRPDF(NSString *path) {
  NSURL *url = [NSURL fileURLWithPath:path];
  PDFDocument *document = [[PDFDocument alloc] initWithURL:url];
  if (!document) {
    return @{@"text": @"", @"pages": @[], @"source": @"unreadable"};
  }

  NSMutableArray<NSDictionary *> *pages = [NSMutableArray array];
  NSMutableString *combined = [NSMutableString string];

  for (NSInteger index = 0; index < document.pageCount; index++) {
    PDFPage *page = [document pageAtIndex:index];
    if (!page) {
      continue;
    }
    NSString *embeddedText = Normalize(page.string);
    CGImageRef image = PageImage(page);
    NSString *visionText = Normalize(Recognize(image));
    if (image) {
      CGImageRelease(image);
    }

    NSString *pageText = @"";
    NSString *source = @"none";
    if (visionText.length > 0 && embeddedText.length > 0) {
      if ([visionText isEqualToString:embeddedText]) {
        pageText = visionText;
      } else {
        pageText = [NSString stringWithFormat:@"%@\n\n%@", embeddedText, visionText];
      }
      source = @"vision+embedded";
    } else if (visionText.length > 0) {
      pageText = visionText;
      source = @"vision";
    } else if (embeddedText.length > 0) {
      pageText = embeddedText;
      source = @"embedded";
    }

    if (pageText.length > 0) {
      [pages addObject:@{@"page": @(index + 1), @"text": pageText, @"source": source}];
      if (combined.length > 0) {
        [combined appendString:@"\n\n"];
      }
      [combined appendString:pageText];
    }
  }

  return @{
    @"text": Normalize(combined),
    @"pages": pages,
    @"source": @"vision+pdfkit"
  };
}

static NSDictionary *OCRImage(NSString *path) {
  NSImage *image = [[NSImage alloc] initWithContentsOfFile:path];
  if (!image) {
    return @{@"text": @"", @"pages": @[], @"source": @"unreadable"};
  }
  NSRect proposed = NSZeroRect;
  CGImageRef cgImage = [image CGImageForProposedRect:&proposed context:nil hints:nil];
  NSString *text = Normalize(Recognize(cgImage));
  return @{
    @"text": text,
    @"pages": text.length > 0 ? @[ @{@"page": @1, @"text": text, @"source": @"vision"} ] : @[],
    @"source": @"vision"
  };
}

int main(int argc, const char * argv[]) {
  @autoreleasepool {
    if (argc < 2) {
      fprintf(stderr, "usage: ocr-helper <file>\n");
      return 1;
    }
    NSString *path = [NSString stringWithUTF8String:argv[1]];
    NSString *ext = [[path pathExtension] lowercaseString];
    NSDictionary *result = nil;
    if ([ext isEqualToString:@"pdf"]) {
      result = OCRPDF(path);
    } else {
      result = OCRImage(path);
    }
    NSError *error = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:result options:NSJSONWritingSortedKeys error:&error];
    if (!data || error) {
      fprintf(stderr, "json-error\n");
      return 1;
    }
    fwrite(data.bytes, 1, data.length, stdout);
    return 0;
  }
}
