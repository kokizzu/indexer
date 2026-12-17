
Dir.glob('**/*/**/*').each do |fname|
    lname = fname.downcase
    next unless lname.include? '/subs/' 
    if lname.end_with? '.srt' or 
        lname.end_with? '.idx' or 
        lname.end_with? '.sub'
        nfname = fname.gsub('/Subs/','/')
        puts "#{fname} #{nfname}"
        File.rename fname, nfname
        s = nfname.downcase
        if s.end_with? '_greek.srt' or 
            s.end_with? '_hungarian.srt' or 
            s.end_with? '_italian.srt' or 
            s.end_with? '_bokmal.srt' or 
            s.end_with? '_polish.srt' or 
            s.end_with? '_portuguese.srt' or 
            s.end_with? '_romanian.srt' or 
            s.end_with? '_russian.srt' or 
            s.end_with? '_spanish.srt' or 
            s.end_with? '_swedish.srt' or 
            s.end_with? '_hrv.srt' or 
            s.end_with? '_czech.srt' or 
            s.end_with? '_danish.srt' or 
            s.end_with? '_dutch.srt' or 
            s.end_with? '_finnish.srt' or 
            s.end_with? '_french.srt' or 
            s.end_with? '_german.srt'
            File.delete nfname
        end
    end
end

$problems = []
def problem filename
    $problems << filename
end

Dir.glob('**/*/*').each do |fname|
    lname = fname.downcase
    if fname.end_with? 'RARBG_DO_NOT_MIRROR.exe' or
    	fname.end_with? 'RARBG.txt' or 
    	fname.end_with? 'www.YTS.MX.jpg' or
    	fname.end_with? 'www.YTS.LT.jpg' or    	
    	fname.end_with? 'www.YTS.AM.jpg' or
    	fname.end_with? 'AhaShare.com.txt'
    	File.delete fname
    end
    next if File.file? fname
    next if lname.end_with? 'subs'
    next unless lname.count('/') == 1
    next if lname.length < 8
    nname = fname
        .gsub('.',' ')
        .gsub('XviD-SaM[ETRG]','')
        .gsub('AAC-RARBG','')
        .gsub('AAC-ETRG','')
        .gsub('x264-VXT','')
        .gsub('HEVC-zsewdc','')
        .gsub('XViD-ETRG','')
        .gsub('MP3-RARBG','')
        .gsub('XviD-HCEA','')
        .gsub('[YTS AG]','')
        .gsub('[YTS LT]','')
        .gsub('[YTS AM]','')
        .gsub('PiGNUS[rarbg]','')
        .gsub('GUACAMOLE[rarbg]','')
        .gsub('WEB h264-CAFFEiNE[rarbg]','')
        .gsub('BLiTZKRiEG[rarbg]','')
        .gsub('ROVERS[rarbg]','')
        .gsub('CAFFEiNE[rarbg]','')
        .gsub('BAE[rarbg]','')
        .gsub('MANiC[rarbg]','')
        .gsub('SOIGNEUR[rarbg]','')
        .gsub('WEBSCR NOGRP','')
        .gsub('VH-PROD[rarbg]','')
        .gsub('JustWatch[rarbg]','')
        .gsub('DiGiCo[rarbg]','')
        .gsub('FREEMAN[rarbg]','')
        .gsub('WEB 13[rarbg]','')
        .gsub('WEB h264-','')
        .gsub('h264-iNTENSO[rarbg]','')
        .gsub('AC3-RARBG','') 
        .gsub('AAC-VXT','')
        .gsub('Hive-CM8','')
        .gsub('RCDiVX[rarbg]','')
        .gsub('HDTV KETTLE','')
        .gsub('WaLMaRT[rarbg]','')
        .gsub('GETiT[rarbg]','')
        .gsub('WEB h264-BAE[rarbg]','')
        .gsub('HDTV CRiMSON[rarbg]','')
        .gsub('by vladtepes3176','')
        .gsub('MP3-XVID','')
        .gsub('MP3-FGT','')
        .gsub('Xvid-CRYS','') 
        .gsub('EN SUBS','')
        .gsub('ENSUBBED','')
        .gsub('iNTERNAL','')
        .gsub('WEB-DL ','')
        .gsub('h264-WEBTUBE','')
        .gsub('FESTiVAL DVDRiP','')
        .gsub('ESX[rarbg]','')
        .gsub('DVD Rip','')
        .gsub('Hive-CM8[oscars]','')
        .gsub('[AC3]-ETRG','')
        .gsub('juggs[ETRG]','')
        .gsub('CREEPSHOW[rarbg','')
        .gsub('juggs{ETRG]','')
        .gsub('BiPOLAR[rarbg]','')
        .gsub('X264-TASTE[rarbg]','')
        .gsub('SaM[ETRG]','')
        .gsub('COCAIN[rarbg]','')
        .gsub('VETO[rarbg]','')
        .gsub('UNVEiL[rarbg]','')
        .gsub('ORBS[rarbg]','')
        .gsub('SURCODE[rarbg]','')
        .gsub('SNOW[rarbg]','')
        .gsub('DOCiLE[rarbg]','')
        .gsub('SCARE[rarbg]','')
        .gsub('iNTENSO[rarbg]','')
        .gsub('DARKFLiX[rarbg]','')
        .gsub('GalaxyRG[TGx]','')
        .gsub('WEBRiP','')
        .gsub('DVDRIP','')
        .gsub('DvDrip','')
        .gsub('SWESUB','')
        .gsub('BluRay','')
        .gsub('H264','')
        .gsub('720p','')
        .gsub('ION10','')
        .gsub('10bit','')
        .gsub('1080p','')
        .gsub('AAC 5','')
        .gsub('1-MZON3','')
        .gsub('BDRip','')
        .gsub('WEBRip','')
        .gsub('HDRip','')
        .gsub('DVDRip','')
        .gsub('BrRip','')
        .gsub('BRRip','')
        .gsub('BRrip','')
        .gsub('scOrp','')
        .gsub('sujaidr','')
        .gsub('UNiQUE','')
        .gsub('BRRiP','')
        .gsub('BDRiP','')
        .gsub('Mantesh','')
        .gsub('XVID','')
        .gsub('TOPKEK','')
        .gsub('XviD','')
        .gsub('XViD','')
        .gsub('HDLiTE','')
        .gsub('YIFY','')
        .gsub('x264','')
        .gsub('x265','')
        .gsub('-FXG','')
        .gsub('DSCP','')
        .gsub(' FGT ','')
        .gsub('AC3-','')
        .gsub('juggs','')
        .gsub(' PROPER ','')
        .gsub('800MB','')
        .gsub('2014 2014','2014')
        .gsub('[] ','')
        .gsub('[w0]',' [w0]')
        .gsub('[w0] ',' [w0]')
        .gsub('  [w0] ',' [w0]')
        .gsub(' -',' ')
        .gsub('  ',' ')
        .gsub(' Of ',' of ')
        .gsub(' And ',' and ')
        .gsub(' the ',' The ')
        .gsub(' In ',' in ')
        .gsub(' At ',' at ')
        .gsub(' By ',' by ')
        .gsub(' On ',' on ')
        .gsub(' for ',' For ')
        .strip
    nname = nname.gsub(/\[(?<year>\d{4})\]/){" #{$1} "}
    nname = nname.gsub(/\((?<year>\d{4})\)/){" #{$1} "}
    nname = nname.gsub(/\s\s+/,' ')
    if !(nname.include? 'next2watch' or
        nname.end_with? 'w0]' or
        nname.end_with? 'w1]' or
        nname.end_with? 'w2]' or
        nname.end_with? 'w3]' or
        nname.end_with? 'w4]' or
        nname.end_with? 'wX]' or
        nname.end_with? 'wXD]' or
        nname.end_with? '=shakycam' or
        nname.end_with? 'wE]')
        nname += ' [w0]'
    end
    if fname != nname 
        puts "#{fname} # #{nname}"
        File.rename fname, nname rescue problem(nname)
    end
end

if $problems.length > 0 
    puts "Duplicate directories: "
    $problems.each do |fname|
        puts fname
    end
end
